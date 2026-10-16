# Pemeriksaan atribusi penurunan performa setelah logic cup

Pemeriksaan 8 September 2026; database lokal dibaca read-only, tanpa generate ulang,
perubahan parameter, atau penulisan prediksi. Periode keluhan belum ditentukan;
analisis memakai dua cohort yang sudah tersedia.

## Hasil yang dapat direproduksi

Dihitung ulang dari `reports/ou_rerun_2026-08-15_to_2026-09-04/comparison.csv`:

| Cohort | N | Benar lama tersimpan | Benar rekonstruksi smile/logit | Benar rekonstruksi canonical |
|---|---:|---:|---:|---:|
| Seluruh O/U | 286 | 184 | 171 | 167 |
| Cup | 27 | 15 | 14 | 14 |
| Liga | 259 | 169 | 157 | 153 |

Ini semua kartu, termasuk gated, bukan Best Bet. Sebanyak 16 dari selisih 17
prediksi benar lama-versus-canonical berasal dari liga. Perbandingan antar-dua
rekonstruksi hanya mengganti probabilitas smile/logit; **bukan cup ON/OFF**.
112 fixture memakai default lambda; provenance PIT seluruh 286 belum dapat
dipastikan. Karena input lama tidak identik, selisih ini bukan estimasi kausal
kerugian akibat perubahan kode tertentu.

Audit `generated_2026-09-06_audit.json` mencakup 49 fixture prapertandingan,
seluruhnya berlabel liga. Tidak ada cup di cohort ini menurut label DB.

## Bukti aktivasi

- `domestic_cup_policy_decisions`: 7 baris, semuanya effective_arm=CONTROL,
  production_effect=NONE, tanggal capture 27 Agustus–3 September UTC.
- Rollout strength/match_state/joint domestic cup yang tersimpan: SHADOW, 0%.
- `uefa_phase_policy_decisions`: 0 baris. Ada event CANARY 10%, tetapi event
  konfigurasi saja tidak membuktikan policy tersebut dipakai pada pertandingan.
- Temuan ini tidak membuktikan seluruh kode cup tidak aktif. Legacy dampening,
  pemilihan sumber parent league, dan venue blending merupakan jalur terpisah.

## Mekanisme dalam kode, bukan atribusi hasil

`llm_service.py` masih menerapkan legacy cup dampening: domestic cup home×0.93,
away×0.90. Cabang itu hanya untuk anggota daftar cup; UEFA memakai faktor per
kompetisi/sumber. `prediction_service.py` juga memiliki blending venue cup.
Penurunan lambda langsung mengubah distribusi gol; dampak neto pada pilihan dan
akurasi perlu mengikuti seluruh transform berikutnya. Tidak ada bukti dari
pemeriksaan ini bahwa pengali tersebut menyebabkan kekalahan historis tertentu.

Commit `a998ce0` (26 Agustus, “PIT cutoffs and cup metadata”) juga mengubah
availability cutoff, pemilihan TeamStats, cache statistik liga, dan pemanggilan
season blending pada pipeline bersama. Jadi penambahan fitur cup terjadi bersama
perubahan yang lebih luas. Status SHADOW policy tidak mengisolasi efek perubahan
upstream tersebut. Belum ada pasangan identik yang mengisolasi efek commit itu.

## Batas kesimpulan

Laporan historical replay awal memiliki 0 pasangan cup ablation yang memenuhi
snapshot: atribusi kausal belum bisa direproduksi. Jangan menyatakan cup sebagai
penyebab tunggal, atau menyatakan model lama pasti unggul pada produksi mendatang.
Jangan rollback seluruh bundle atau memilih threshold dari cohort ini.

Untuk menetapkan penyebab, diperlukan periode/release yang dimaksud dan pasangan
snapshot input historis lengkap. Bandingkan sumber statistik/PIT, cup dampening,
venue blend, dan policy phase satu per satu; untuk keluhan liga sertakan kontrol
liga. Ukur probabilitas pada kontrak tetap serta hasil Best Bet final secara
terpisah dari hit rate kartu. Historical backfill tidak boleh disebut forward PIT.
