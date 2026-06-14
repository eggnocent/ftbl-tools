# Desain: SINGLE_BOOK Anchor/Execution + CLV (review eksternal #4, revisi 2026-06-14)

Status: **DESIGN (SINGLE_BOOK mode)**. Keputusan user: **TIDAK pakai The Odds API.
Odds full dari 1xBet.** Tak ada sumber sharp/consensus independen.

## Prinsip (revisi dari draft sebelumnya)

Draft awal mengasumsikan ada sumber **sharp/consensus terpisah** (The Odds API) sebagai
anchor. **Asumsi itu DIHAPUS.** Sekarang:

```
odds_reference_mode        = SINGLE_BOOK
independent_anchor_available = false
anchor_source              = 1xBet
execution_source           = 1xBet
```

Anchor source == execution source == **1xBet**. Yang membedakan hanya **SNAPSHOT WAKTU**:
- **entry snapshot** — odds 1xBet saat prediksi dibuat (`odds_at_prediction`).
- **closing snapshot** — odds 1xBet mendekati kickoff (`odds_at_close`).

## Konsekuensi jujur (tidak boleh di-overclaim)

Karena cuma satu book:
1. **TIDAK ADA "sharp CLV".** Istilah "sharp" DILARANG di kode/dok — tak ada sharp source.
2. **book_CLV / single_book_CLV** = `implied_1xbet_close − implied_1xbet_entry` untuk pick kita.
   Ini **HANYA line-movement di 1xBet** — bukan bukti mengalahkan pasar tajam. Berguna
   sebagai sinyal lemah (1xBet gerak ke arah kita = harga entry kita lebih baik dari closing-
   nya sendiri), TAPI bukan closing-line-value gold-standard (yg butuh sharp/consensus).
3. **Sirkularitas anchor TAK BISA dihindari via source-split** (tak ada source lain). Maka
   ditangani via **kebijakan**: kalau λ di-anchor ke 1xBet untuk suatu market family →
   value-bet family itu **di-suppress** atau dilabeli **risk-policy-only** (BUKAN value
   discovery). Ini SUDAH diimplementasi: NT-XConf guard family-specific (#1) — SIDE selalu
   suppress saat anchored, TOTAL per-market.

## Schema (Prediction — ALTER idempotent, no breaking change)

```
odds_reference_mode      TEXT     # "SINGLE_BOOK"
# CLV (book-only; odds_at_prediction/odds_at_close existing = 1xBet entry/close)
# book_CLV dihitung on-the-fly dari dua snapshot itu — tak perlu kolom.
# Anchor-compression capture (#8 — jawab "model punya sinyal atau cuma dikompres anchor?"):
pre_anchor_model_prob    REAL     # P(pick) model SEBELUM λ di-anchor ke 1xBet
post_anchor_model_prob   REAL     # P(pick) model SESUDAH anchor
pre_anchor_edge          REAL     # pre_anchor_model_prob − implied_1xbet
post_anchor_edge         REAL     # post_anchor_model_prob − implied_1xbet
anchor_compression       REAL     # pre_anchor_edge − post_anchor_edge (berapa edge ditelan anchor)
```
(`odds_at_prediction`/`odds_at_close` existing tetap = 1xBet entry/close. Tak perlu kolom
anchor terpisah karena anchor = book yg sama.)

## CLV semantics (SINGLE_BOOK)

- **book_CLV** = `implied_1xbet_close − implied_1xbet_entry` (pp), per pick.
  - >0 konsisten = entry kita lebih baik dari closing 1xBet (sinyal lemah harga, bukan edge vs sharp).
  - Caveat WAJIB di output: "line movement di 1xBet, bukan bukti mengalahkan sharp market".
- `compute_clv`/`compute_clv_summary` existing SUDAH menghitung ini (open vs close 1xBet) —
  cukup **rename label** ke `book_CLV` + tambah `odds_reference_mode` di output. Tak ada
  perubahan matematis.

## Anchor-compression (#8) — observasi inti

Saat NT guard meng-anchor λ ke 1xBet, simpan per-market (minimal 1x2):
- `pre_anchor_model_prob` (dari λ pra-anchor `_lam_pre_anchor`),
- `post_anchor_model_prob` (dari λ pasca-anchor),
- `pre_anchor_edge`, `post_anchor_edge` vs implied 1xBet,
- `anchor_compression = pre_anchor_edge − post_anchor_edge`.

**Gunanya:** jawab pertanyaan friend — "pre-anchor model benar-benar punya sinyal, atau cuma
dikompres anchor?" Forward eval: kelompokkan match anchored berdasar `pre_anchor_edge` besar →
cek apakah pick pre-anchor (arah model asli) MENANG. Kalau menang → anchor mungkin terlalu
agresif (buang edge nyata). Kalau kalah → anchor benar (edge itu phantom). Tanpa capture ini,
pertanyaan tak terjawab.

## Joint-λ shadow (#9)

`market_implied_lambdas_joint` tetap **shadow**, dinamai **`joint_lambda_1xbet_shadow`** di
log/field (semua dari 1xBet, bukan multi-source). Tak dipakai produksi.

## Dashboard evaluasi (#10) — yang HARUS dinilai

`/api/eval/calibration-by-regime` + CLV summary, forward:
1. **Apakah guard mengurangi loss di regime bahaya?** Bandingkan kalibrasi/akurasi
   `guard_fired` on-vs-off (x_confed). Guard sukses bila on-regime loss/ignorance ≤ off saat
   guard aktif (bukan malah buang pick benar).
2. **Apakah book_CLV positif konsisten?** Per market/regime — sinyal lemah harga 1xBet.
3. **Apakah pre-anchor model punya sinyal atau cuma dikompres?** Via `anchor_compression` +
   forward outcome pick pre-anchor (lihat #8).

## Yang TIDAK berubah
- Arah pick, λ pipeline. Single book = mode operasi sekarang (cuma di-EKSPLISIT-kan + di-capture).
- Item 7 (suppress/label saat anchored) sudah jalan via guard family-specific #1.
