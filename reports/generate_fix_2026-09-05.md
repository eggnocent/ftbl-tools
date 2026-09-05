# Perbaikan generate — 5 September 2026

Perbaikan diterapkan pada checkout/backend lokal port 8001 dan database lokal. Backend berjalan dengan uvicorn reload; endpoint antrean kembali HTTP 200 dan idle setelah perubahan. Lima prediksi lama tidak diregenerasi atau ditimpa. Jurnal perubahan data mencatat operasi lokal; push kode tidak otomatis menerapkan operasi database tersebut pada lingkungan lain.

## Perubahan

| Masalah terkonfirmasi | Perbaikan dan verifikasi |
|---|---|
| Label `K-League 1 2026` tidak terbaca oleh filter season `2026` | Pembaca menerima label ekuivalen dengan scope kompetisi, season, dan cutoff yang sama. Label split-year ambigu tetap ditolak. 104 fixture lokal dinormalisasi, termasuk 76 finished; hanya kolom season diubah. Refresh fixture juga menormalisasi label tersebut tanpa mengubah payload evidence provider. |
| Total statistik SC dibagi jumlah laga PIT yang berbeda | `sc_matches_played` menyimpan denominator provider sebelum seasonal blend/arbitrasi mengubah `matches_played`. DVI Pohang 23 → 0,92; CAI 1,729 → 0,069; faktor DVI terhadap lambda lawan 1,10 → 1,0126. |
| Label sumber arbitrasi dipakai sebagai nama kompetisi | Scope kompetisi disimpan terpisah dari label `arbitrated:sofascore_pit`, sehingga seasonal reader tidak mencari liga dengan nama sumber tersebut. |
| Respons LLM melewati deadline tetapi antrean masih menunggu | Pemanggilan dengan budget dibatasi deadline absolut; waktu antre kapasitas dan timeout HTTP mengikuti sisa budget. Retry SDK dimatikan agar retry fisik tunduk pada budget aplikasi. Respons terlambat tidak dapat mengubah prediksi. |
| Respons JSON kosong/tidak valid memberi status `Expecting value` | Respons structured kosong dengan finish `stop` mendapat maksimal satu retry dengan cap token sama, mengikuti budget. Jika tetap gagal, status stabil `EMPTY_LLM_RESPONSE`/`INVALID_LLM_JSON` dan metadata provider dipertahankan. |
| V3.2 shadow memakai konfigurasi mirror sebagai kontrak generation | Runner memuat kontrak generation yang benar dan memverifikasi identitas treatment terhadap mirror. Kegagalan governance diklasifikasikan sebagai skip, bukan provider failure. |
| Snapshot best bet masih `ACTIVE` setelah hasil final `NO_BET` | Readiness diselaraskan setelah selector ekonomi, DeepSeek, dan entry gate terakhir; hasil yang sama diteruskan ke feature snapshot. |
| Dua trace selector O/U tampak seperti mutasi produksi | Log `[OU-Run]` membedakan hasil produksi dan perbandingan `legacy_diagnostic`. Perbandingan tetap tidak mengganti hasil produksi. |

## Data dan bukti

- Audit awal: [generate_log_audit_2026-09-05.md](generate_log_audit_2026-09-05.md).
- Jurnal repair dengan seluruh row sebelum perubahan: [k_league_season_repair_2026-09-05.json](k_league_season_repair_2026-09-05.json). Status APPLIED; 104 row diverifikasi tidak berubah di luar season. Timestamp `updated_at` dipertahankan agar normalisasi label tidak mengubah cutoff historis.
- Verifikasi input pada cutoff audit: [generate_fix_input_verification_2026-09-05.json](generate_fix_input_verification_2026-09-05.json). Delapan tim K League kini memiliki 12–14 laga PIT, sebelumnya 0–1; denominator SC tetap 24–26 laga provider. Ini verifikasi input, bukan hasil prediksi baru atau backtest profitabilitas.
- Klasemen K League masih tidak tersedia di database. `Rank #?` tetap benar untuk kondisi data tersebut.

## Validasi

244 tes lulus dalam 60,41 detik: regresi insiden, budget/deadline/provider, seasonal blend dan SC, readiness, mirror V3.2, source arbitration, ekonomi/selector best bet, integritas dan forward window O/U, serta production canary. Tes deadline menggunakan provider terblokir dan memastikan fallback kembali sebelum provider selesai; tes metadata memastikan fakta respons worker dan sisa timeout diteruskan. `git diff --check` bersih. Warning deprecation `datetime.utcnow()` sudah ada pada jalur terkait.

Tidak ada panggilan LLM berbayar atau generate penuh baru untuk validasi ini. HTTP request yang sudah berjalan dapat selesai setelah caller beralih ke fallback; slot concurrency tetap ditahan sampai transport selesai. Pemakaian token yang baru diketahui setelah deadline dicatat sebagai `[LLM-LateCompletion]` dengan logical ID dan `production_effect=NONE`; audit prediksi yang sudah final tidak ditulis ulang, sehingga biaya akhir transport terlambat mungkin belum tercakup dalam agregat audit tersebut.

## Evaluasi O/U berikutnya

Manifest lama dipertahankan. Sebelum periode pengamatan dimulai, dibuat [ou_canonical_21d_v2_generate_integrity.json](experiments/ou_canonical_21d_v2_generate_integrity.json), yang merujuk hash manifest lama dan membekukan kode setelah perbaikan. Hash sumber kini mencakup helper season, source arbitration, dan readiness sebagai dependency.

Periode tetap **6 September 2026 00:00 WIB hingga 27 September 2026 00:00 WIB eksklusif**. Threshold, strata, seed bootstrap, minimum sampel, dan metrik utama tetap sama. Tidak ada tuning dari data tiga minggu sebelumnya. Cron evaluasi yang sama sudah diarahkan ke manifest/output v2; pekerjaan closing evidence tidak berubah. Dry run evaluator menghasilkan `SCHEDULED`, tanpa version deviation dan tanpa klaim kesiapan strategi.

```bash
PYTHONDONTWRITEBYTECODE=1 venv/bin/python -B -m backend.tools.evaluate_ou_forward_window --manifest reports/experiments/ou_canonical_21d_v2_generate_integrity.json --output reports/ou_forward_21d_v2_generate_integrity
```
