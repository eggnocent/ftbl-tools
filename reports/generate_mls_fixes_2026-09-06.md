# Perbaikan generate MLS, 6 September 2026

Policy Best Bet baru: `aggressive_net_ev_v2`. Versi baru memisahkan hasil sesudah perbaikan dari dua keputusan `v1` yang sudah tersimpan. Threshold ekonomi tidak diubah.

## 1. Modul pemain pada fallback λ

Sebelumnya modul ACTIVE hanya menulis `adj_lambda`, sehingga hilang ketika opponent-xGA adjustment tidak tersedia. Sekarang ia menggunakan baseline venue/musim yang valid melalui carrier `_player_module_fallback_lambda`. `adj_lambda` tidak dibuat secara palsu: OffEff tetap berjalan, xG asli tetap menjadi denominator momentum, dan multiplier tidak diaplikasikan dua kali di llm_service. Mode off/prompt-only dan data tanpa baseline tetap tidak melakukan injeksi.

Replay read-only dari OuReplaySnapshot 6 dan 7 serta PlayerModuleSnapshot asli:

| Match | λ sebelum | λ sesudah |
|---|---|---|
| 46499 Portland–Minnesota | 1,68 / 1,35 | 1,69 / 1,39 |
| 46500 Vancouver–St. Louis | 2,34 / 0,98 | 2,39 / 1,00 |

Angka tabel mengikuti pembulatan output replay. Prediksi tersimpan tidak ditimpa. Bukti: `reports/diagnostics/mls_player_lambda_replay_2026-09-06.json`.

## 2. Atribusi gate

Gate/advisory pilihan analisis hanya diteruskan ke kontrak dengan arah dan garis yang sama. `xga_low` dari BTTS Yes tidak diwariskan ke BTTS No; edge-floor Under 3.5 tidak diwariskan ke Over 2.5. Informasi ketidakpastian kandidat tetap dihitung dari kontraknya sendiri.

## 3. Shadow V3.2

Dua `JSON_INVALID` ternyata memiliki runtime `LLM_STAGE_DEADLINE_EXCEEDED` dan `physical_request={}`. Tidak ada respons JSON yang bisa dinilai. Preflight sekarang menggunakan deadline tahap, dan penolakan deadline diklasifikasikan `SKIPPED_BUDGET`, dengan schema/semantic/evidence validity `null`. Parser JSON tidak dilonggarkan.

Baris 316 dan 317 diperbaiki setelah disalin ke `reports/diagnostics/v32_status_before_correction_20260906T015621.json`. Pemanggilan berikutnya tidak akan memulai shadow setelah jendela tahap berakhir. Provider failure atau JSON yang benar-benar rusak tetap dilaporkan sebagai kegagalan sesuai jenisnya.

## 4. Evidence latency

Thinking menambahkan headroom besar di atas permintaan output 350 token. Uji langsung dengan ceiling 2.048 token selesai 16,09 detik tetapi seluruh token dipakai reasoning; hasilnya `LLM_OUTPUT_TRUNCATED`, tanpa JSON. Karena itu solusi final memakai structured output tanpa thinking, ceiling fisik 1.024 token, maksimal tiga klaim dan analisis singkat. Ceiling mencakup seluruh token dan tidak bisa dinaikkan otomatis oleh retry truncation.

Uji langsung ke DeepSeek menggunakan fixture diagnostik menghasilkan **VALID dalam 2,88 detik**, 292 completion token, transport strict tool. Tidak ada prediksi pertandingan ditulis. Ini bukti satu panggilan, bukan jaminan latensi semua request. Deadline bersama dan cadangan selector final tetap berlaku.

Mode generation tercatat sebagai `evidence_structured_bounded_v1`; identitas runtime melaporkan `thinking_mode=false`. Izin treatment thinking lama tidak diwariskan: apabila treatment lama masih dikonfigurasi, evidence baru tidak boleh memutasi probabilitas atas nama treatment tersebut. Best Bet tetap dipilih oleh selector final dari ekonomi Python. Registrasi/promosi eksperimen probabilitas baru merupakan tindakan terpisah; tidak dilakukan diam-diam dalam perbaikan latency.

## Validasi dan rilis

207 tes gabungan lulus. Setelah penambahan assertion OffEff, pencegahan double-apply, pemisahan treatment dan versi policy, 65 tes terkait kembali lulus. Uji awal berhasil mereproduksi gate salah dan klasifikasi shadow salah sebelum fix. Uji provider membuktikan hard cap serta kegagalan truncation tidak menaikkan budget kembali.

Manifest forward `ou_canonical_21d_v4_generate_fixes.json` dan `best_bet_aggressive_net_ev_v2.json` memakai hash kode/config baru. Periode tetap 7–27 September 2026 WIB. Jadwal v3 yang belum dimulai diganti ke v4; manifest dan hasil lama tetap dipertahankan. Coverage v2 dimulai terpisah; dua pick v1 tidak dimasukkan sebagai keberhasilan v2.

Perubahan berlaku untuk generate berikutnya di backend lokal dengan reload. Belum di-commit/push. Perubahan ini memperbaiki penerapan dan pencatatan; tidak membuktikan peningkatan akurasi atau profit.
