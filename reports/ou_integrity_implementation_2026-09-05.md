# Implementasi integritas Over/Under — 5 September 2026

Perubahan ini memperbaiki integritas waktu dan menyatukan sumber probabilitas. Threshold selector, DCI, H2H, GAP, xGA, confidence, dan kebijakan Best Bet tidak dituning dari hasil 15 Agustus–4 September.

## Perilaku produksi

- Kickoff `Match.match_date` tetap WIB-naive; timestamp observasi/capture tetap UTC. Offset aware dikonversi ke UTC sebelum tzinfo dilepas.
- Entry membutuhkan timestamp exact line, quote dan keputusan sebelum kickoff. Tidak ada fallback timestamp global atau jam sekarang. Quote live ditolak.
- Closing memakai batch fetch terbaru, exact line yang sama, window inklusif T−15/T+5. Quote sesudah kickoff membutuhkan bukti `PREMATCH`; provider yang belum memberi bukti itu dicatat `UNKNOWN` dan ditolak. Retry bertahan sampai deadline, lalu terminal. Runner menyapu pending yang sudah kedaluwarsa.
- Probabilitas O/U berasal dari `total_distribution`, lewat lima state settlement yang sama dengan EV. Satuan internal 0–1; `model_pct` hanya display. Smile dan logit O/U UEFA disimpan sebagai pembanding diagnostik. Transformasi lambda upstream tetap aktif.
- Probabilitas dan versi policy dipersist ke Prediction/API dan evidence. Value detection menggunakan field terstruktur untuk record baru; parser reasoning hanya untuk record legacy tanpa versi.
- Distribusi hilang/invalid, probabilitas tidak cocok, entry melewati kickoff, atau kegagalan penyimpanan evidence memblokir O/U Best Bet. Pemeriksaan diulang setelah pemilihan akhir.

## Evidence dan replay

`ou_replay_snapshots` menyimpan input selector sebelum mutasi, output control dan legacy, output yang dipublikasikan, input upstream, sumber/fitur/readiness, konfigurasi dan artifact koefisien serta checksum kode. Snapshot terpisah dari Prediction dan trigger SQLite menolak UPDATE/DELETE.

Runner hanya menggunakan snapshot lengkap dengan versi runtime yang cocok. Control harus cocok dengan direction, line, gate, probability, quote, dan status eksekusi sebelum hasil ablation dapat dipakai. Perubahan di hilir yang menyebabkan control berbeda dicatat `BASELINE_MISMATCH`.

Delapan arm audit: GAP, H2H, xGA, seluruh efek DCI O/U, PL redirect, cross-market O/U, cup dampening, cup venue blend. Arm terakhir memerlukan nilai sebelum blend dan reference/transform lanjutan yang tersimpan; transform tidak direkonstruksi dengan membalik lambda akhir. Tidak ada mutasi environment/global toggle untuk menjalankan arm. Tidak ada panggilan LLM tambahan.

Audit cohort dibekukan dari 286 fixture pada laporan sebelumnya. Seluruh 2.288 pasangan fixture/arm saat ini berstatus `INSUFFICIENT_SNAPSHOT`. Riwayat tersebut tidak mempunyai input replay yang lengkap; hasil ini bukan bukti bahwa satu rule tertentu menyebabkan kerugian U3.5.

## Migrasi dan laporan

Migrasi baru `20260905_ou_time_v2` bersifat read-only tanpa `--apply`. Apply membuat backup memakai SQLite backup API, mengaudit ulang di dalam transaction, menyimpan status lama/baru beserta timestamp dan alasan, lalu mencatat versi migrasi. Tidak ada odds/probabilitas/skor/PNL yang direkonstruksi. Quarantine dan status invalid tidak dipromosikan. Closing invalid hanya menggugurkan CLV; ROI tetap bisa menggunakan entry valid.

```bash
venv/bin/python -B -m backend.tools.migrate_ou_time_evidence --output reports/ou_time_preflight_2026-09-05.json
venv/bin/python -B -m backend.tools.migrate_ou_time_evidence --apply --output reports/ou_time_migration_2026-09-05.json
venv/bin/python -B -m backend.tools.audit_ou_replay
venv/bin/python -B -m backend.tools.evaluate_ou_exact_line_performance --output-json reports/ou_exact_line_after_time_fix.json
```

## Validasi prospektif

Setelah release selesai, manifest dimulai pada 00:00 WIB berikutnya dan berakhir eksklusif 21 hari kemudian. File manifest tidak ditimpa oleh `--start`. Kode/config/artifact yang berbeda dicatat terpisah sebagai deviation, bukan dicampur ke cohort utama.

Primary: Brier Over 2.5 canonical dibanding legacy dan market pada exact contract yang sama. Secondary: Over 3.5, logloss, bias, ROI dan CLV; pembagian all/ungated/actual Best Bet dan subgroup league/cup/selection/gate. Bootstrap paired 10.000 iterasi, seed 20260905, ditambah day-block sensitivity. ROI dan CLV mempunyai denominator masing-masing. Fixture tanpa skor final tetap pending; tidak ada fixture tambahan setelah batas akhir.

```bash
venv/bin/python -B -m backend.tools.evaluate_ou_forward_window --start
venv/bin/python -B -m backend.tools.evaluate_ou_forward_window
```

Bila sampel tidak mencapai 300 fixture unik dan 50 per empat strata, laporan akhir `INCONCLUSIVE`; window tidak diperpanjang otomatis. Memenuhi jumlah sampel tidak otomatis membuktikan profitability atau strategy readiness. Laporan lama tetap menyimpan pemeriksaan CI ROI/CLV dan konsentrasi liga.

## Rollback

Pertahankan migrasi waktu, status audit, dan snapshot. Jangan menghidupkan kembali closing yang invalid. Bila canonical invariant gagal, O/U tetap abstain; diagnostik legacy tidak menjadi fallback otomatis. Perubahan kode/config selama window membutuhkan versi/cohort baru yang dinyatakan eksplisit.

## Hasil release

- Selesai 5 September 2026, 08:55 WIB. Backend lokal merespons HTTP 200 setelah auto-reload.
- 271 tes lolos pada 24 file tes, termasuk integrasi immutable replay, cup ablation, lima state settlement, migrasi, bootstrap/window, 1X2/AH/UEFA, production canary, dan DeepSeek Best Bet. `git diff --check` bersih.
- Migrasi mengaudit 465 baris dan memperbaiki 36 baris: 28 entry, 10 closing, dengan overlap. Enam closing periode tiga minggu termasuk yang digugurkan. Semua 83 quarantine tetap quarantine; evidence eligible kini 295.
- Verifikasi terhadap backup: 0 perubahan odds entry, probabilitas, skor, atau PNL. Postflight: 0 perubahan status tersisa. Backup konsisten 5.230.292.992 byte berada di `backups/football_before_20260905_ou_time_v2_20260905T015224674247.db`.
- Backup menggunakan read transaction tetap agar penulisan concurrent tidak mengulang penyalinan. Tes concurrent write membuktikan backup mempertahankan snapshot awal.
- Window frozen: **6 September 00:00 WIB sampai sebelum 27 September 00:00 WIB**. Status awal `SCHEDULED`. Cron laporan pukul **00:15 WIB, 6–27 September 2026**; job closing yang sudah ada tetap aktif. Manifest: `reports/experiments/ou_canonical_21d_v1.json`.
- Data masa depan belum tersedia; belum ada klaim peningkatan akurasi atau profitability.

Artifact review:

- `reports/ou_time_migration_2026-09-05.json`: audit seluruh perubahan status.
- `reports/ou_time_migration_verification_2026-09-05.json`: verifikasi terhadap backup.
- `reports/ou_time_postflight_2026-09-05.json`: idempotence setelah apply.
- `reports/ou_historical_replay_2026-09-05.{json,csv,md}`: klasifikasi delapan arm pada cohort historis.
- `reports/ou_exact_line_after_time_fix.json`: laporan historis dengan denominator ROI/CLV terpisah.
- `reports/ou_forward_21d.{json,csv,md}`: laporan validasi prospektif.
