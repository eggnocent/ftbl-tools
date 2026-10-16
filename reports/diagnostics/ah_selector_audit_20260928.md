# Audit selector Asian Handicap — 28 September 2026

## Pertanyaan

Apakah bukti point-in-time dari database membenarkan perubahan selector AH produksi,
terutama setelah cohort aktif didominasi garis `-0.25`?

## Metode dan batas

- Database dibaca read-only.
- Settlement memakai `backend.core.ah_settlement.settle_ah` dan skor final.
- Untuk hasil taruhan/ROI hanya dipakai quote selected-line yang berstatus valid dan
  tersedia sebelum kickoff; no-bet dan baris tanpa quote tidak dihitung sebagai taruhan.
- Selector pembanding berasal dari ledger immutable `ah_forward_evaluations`:
  `target_matched_exact_v2` (arm target/produksi) dan `price_aware_shadow_v1`.
- Cohort setelah 9 September masih terbuka sampai 30 September WIB. Angka di bawah
  bersifat sementara dan bukan alasan cutover otomatis.

## Hasil kebijakan arah aktif

Dalam `predictions`, terdapat 227 prediksi AH berlabel `model_margin_direction_v1`
yang dibuat sejak 9 September; 206 sudah memiliki hasil final pada saat audit.
192/206 (93,2%) memilih `-0.25`.

Ledger forward untuk arm produksi mencakup 219 observasi sejak 13 September. Dari
178 quote entry valid, 172 sudah settled. Di 172 taruhan itu:

| Ukuran | Hasil |
|---|---:|
| ROI flat 1 unit | −13,8% (−23,754 unit) |
| Effective settlement rate | 49,7% |
| Settlement | 73 win, 1 half-win, 47 half-loss, 51 loss |
| Closing quote valid | 19 |

Hampir seluruh taruhan berada di garis `-0.25`:

| Selection | N | Effective rate | ROI |
|---|---:|---:|---:|
| Home −0.25 | 95 | 51,9% | −13,9% |
| Away −0.25 | 69 | 45,4% | −12,6% |

Di antara baris produksi yang ungated dan executable (N=110), ROI −2,6% dan
effective rate 54,6%. Segmen gated N=62, ROI −33,6%, effective rate 41,4%.
Pemisahan ini menunjukkan gate membantu memilah risiko, tetapi sampelnya masih
pendek dan gate yang ada belum membuat permukaan produksi menguntungkan.

## Eksperimen rule pada holdout waktu

Saya uji rule `not gated AND abs(expected_margin) >= 0.50` tanpa mencari threshold
baru. Ini threshold margin yang sudah disebut dalam kebijakan. Dari 172 taruhan
forward produksi, 171 terhubung ke snapshot Prediction yang masih tersedia; satu
baris tidak punya `prediction_id`, jadi tidak bisa dipakai untuk mengukur margin.
171 baris diurutkan menurut kickoff: 119 paling awal sebagai development dan 52
terbaru sebagai holdout.

| Rule | Development N / ROI | Holdout N / ROI |
|---|---:|---:|
| Semua taruhan | 119 / −18,6% | 52 / −1,3% |
| Ungated | 79 / −7,7% | 30 / +14,0% |
| Ungated dan `abs(margin) >= 0.50` | 22 / +23,7% | 11 / −8,8% |
| Ungated dan `abs(margin) < 0.50` | 57 / −19,9% | 19 / +27,1% |

Rule margin 0.50 yang tampak kuat di development berubah rugi di holdout, sedangkan
band di bawah 0.50 berbalik dari rugi ke untung. Hasil ini menunjukkan sampel
terlalu kecil dan sensitif terhadap urutan tanggal untuk mengubah threshold.
Filter ungated lebih stabil arahnya, tetapi juga belum merupakan strategi validasi:
holdout N=30 masih singkat dan belum mewakili satu siklus liga.

Sebagai deskripsi tambahan, dalam 171 baris tersebut `Home -0.25` N=60 memiliki
ROI −1,8%; `Away -0.25` N=45 ROI +1,0%. Kedua titik estimasi dekat nol, jadi data
forward exact quote ini belum mendukung larangan atau preferensi sisi khusus untuk
line `-0.25`.

### Pemeriksaan kualitas edge

Kolom `AhForwardEvaluation.model_edge` juga tidak selalu memakai satuan yang sama.
Pada 177 baris arm produksi terbaru yang memiliki edge dan teks reasoning,
11 baris berbeda lebih dari 2 poin persentase: contohnya reasoning `edge=+0.8%`
tersimpan sebagai `model_edge=0.8`, padahal format fraksi yang dipakai baris lain
adalah `0.008`. Ini berasal dari heuristik konversi `_model_edge` yang menebak satuan
dari besar angka. Karena itu eksperimen threshold atas besar absolut `model_edge`
belum aman; tabel di atas memakai outcome, gate beku, dan expected margin dari
reasoning, bukan threshold magnitudo edge.

## Pembanding forward: price-aware shadow

Pada tanggal yang sama, `price_aware_shadow_v1` mencatat 219 observasi. Setelah
settlement dan quote valid, 108 pick berstatus BET dapat dinilai:

| Arm | Pick executable settled | ROI | Effective rate | Valid close |
|---|---:|---:|---:|---:|
| target_matched_exact_v2 | 172 | −13,8% | 49,7% | 19 |
| price_aware_shadow_v1 | 108 | −16,8% | 21,1% | 20 |

Pada 99 match yang menghasilkan taruhan settled di kedua arm, selisih profit
rata-rata kandidat terhadap produksi adalah −0,0068 unit per match. Bootstrap
batas bawah 95% sebesar −0,336 unit; intervalnya lebar. Perbandingan CLV pada
periode ini hanya memiliki dua pasangan valid, jadi belum cukup untuk menyatakan
ada perbaikan harga.

Evaluasi seluruh sejarah arm, bukan hanya jendela aktif, menghasilkan 257 pasangan
settled dengan mean profit delta `price_aware - target_matched` +0,0708 unit,
tetapi batas bawah 95% −0,1643; mean CLV delta −0,0007 dengan batas bawah
−0,0014. Promotion gate resmi tetap **INSUFFICIENT_VALID_CLOSING_SAMPLE**:
19 close valid di baseline dan 4 di shadow, sementara minimum masing-masing 140.

## Replay arah retrospektif

Replay berpasangan yang sudah ada membandingkan arah lama (underdog saat margin
tipis) dengan `model_margin_direction_v1` pada 49 input selector identik dari
6 September. Headline ROI kartu AH adalah −25,2% vs +6,4%, tetapi pada subset
ungated di kedua arm (N=20) keduanya tetap rugi: −27,4% vs −10,1%. Replay ini
retrospektif, satu hari, dan bukan bukti forward. Ia hanya mendukung penghapusan
pembalikan arah otomatis; ia tidak memvalidasi policy baru.

## Keputusan

**Jangan cutover ke `price_aware_shadow_v1` dan jangan mengubah kebijakan arah
produksi dari bukti ini.** Selector aktif underperform di cohort terbaru, tetapi
alternatif yang tersedia belum menunjukkan keunggulan yang meyakinkan, dan
closing-line evidence terlalu tipis. Lanjutkan pengumpulan sampai cohort berakhir
30 September, lalu evaluasi lagi menggunakan identitas runtime/policy yang
terdaftar dan hanya quote exact sebelum kickoff.

Perhatian utama tetap konsentrasi `-0.25`. Evaluasi akhir sebaiknya memisahkan
Home/Away, gated/ungated, margin model, dan final published best bet dari ledger
immutable. Jangan gunakan `Match.best_bet` sebagai riwayat publikasi; nilainya
merupakan cache yang dapat ditimpa.

## Sumber lokal

- `backend/tools/evaluate_ah_forward_evidence.py`
- `backend/services/ah_forward_evaluation_service.py`
- `reports/ah_direction_replay_2026-09-07.json`
- `reports/experiments/ah_model_margin_direction_v1.json`
