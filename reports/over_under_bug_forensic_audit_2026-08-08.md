# Audit Forensik Bug Over/Under

Tanggal: 2026-08-08  
Mode: read-only terhadap source dan database `football.db`; fixture reproduksi memakai SQLite in-memory.  
Tujuan: membuktikan bug flow O/U, mengukur dampak evidence lokal, dan menentukan apakah performance market dapat dinilai.

## Putusan

Lima bug flow direproduksi secara deterministik. Ketiganya yang paling berbahaya adalah capture entry pasca-kickoff yang masih `VALID`, duplikasi evidence ketika prediksi diregenerate, dan generic CLV yang memakai main line 2.5 untuk pick 3.5. Evidence lokal belum memenuhi syarat untuk mengukur ROI/CLV O/U: tidak ada row strict yang sudah memiliki close dan settlement valid.

## Kontrak yang diaudit

Untuk seluruh keputusan executable dan pengukuran performa, satu observasi O/U harus memiliki:

1. direction dan line yang sama pada selection, quote entry, quote close, dan settlement;
2. quote raw dan implied yang benar-benar tersedia pada selected line, bukan hasil interpolasi/fallback;
3. capture entry terjadi sebelum kickoff;
4. maksimal satu evidence per observasi `(match, direction, line, selector arm)`;
5. quote close pada selected line berada di window T-15 sampai T+5;
6. metric hanya memakai cohort yang memenuhi seluruh syarat di atas.

## Reproduksi deterministik

Semua repro di bawah memakai `venv/bin/python` dan SQLite `:memory:`; tidak menyentuh data operasional. Assertion sengaja mengharapkan perilaku benar, sehingga command berakhir merah pada kode saat ini.

| ID | Gejala yang dibuktikan | Expected | Actual | Penyebab langsung |
|---|---|---|---|---|
| OU-01 | Snapshot lama dicapture satu menit setelah kickoff | `EXCLUDED_NOT_PRE_KICKOFF` | `VALID` | entry hanya membandingkan `entry_snapshot_at` dengan kickoff, bukan `captured_at` |
| OU-02 | Generic CLV membaca `Under 3.5` dari snapshot totals 2.5 | `None` | `0.48` | `_get_relevant_implied()` tidak memvalidasi line O/U |
| OU-03 | Under 3.5 tanpa exact quote digate MinOdds | tidak ada gate berbasis harga sintetis | `gated=True`, odds 1.148 interpolated | `_pick_raw_odds()` menginterpolasi/fallback walau resolver execution menolak quote itu |
| OU-04 | Dua persist untuk selection sama | satu row evidence | dua row | `capture_entry_snapshot()` selalu `add()`; schema tidak idempotent |
| OU-05 | Close 3.5 lama dengan 2.5 baru | `EXCLUDED_OUTSIDE_CLOSE_WINDOW` | `VALID` | `fetched_at` global diambil dari line terbaru mana pun |
| OU-06 | Close awal missing, lalu quote muncul sebelum kickoff | `VALID` pada retry | tetap `MISSING_EXACT_QUOTE` | retry hanya memilih row `closing_status=PENDING` |

### Feedback-loop yang sudah dijalankan

1. **OU-01:** fixture `captured_at=kickoff+1m`, `market_odds.fetched_at=kickoff-1h` menghasilkan `{expected: EXCLUDED_NOT_PRE_KICKOFF, actual: VALID}`.
2. **OU-02:** `_get_relevant_implied('over_under', 'Under 3.5', {'totals': {'line': 2.5, 'implied_under': .48}})` menghasilkan `0.48`, bukan `None`.
3. **OU-03:** selector fixture memilih `Under 3.5`, memberi `implied_source='interpolated'`, lalu memberi gate `MinOdds: pick odds 1.148 < 1.30`.
4. **OU-04:** dua pemanggilan `capture_entry_snapshot()` pada match/selection identik menghasilkan dua row.
5. **OU-05:** fixture 2.5 pada T-3m dan 3.5 pada T-2h membuat close Under 3.5 `VALID`, karena summary memberi `fetched_at=T-3m`.
6. **OU-06:** capture pertama tanpa selected line menjadi `MISSING_EXACT_QUOTE`; capture kedua dengan quote exact tidak mengubah row karena query hanya mengambil `PENDING`.

Source utama: `backend/services/ou_forward_evaluation_service.py:66-157`, `backend/services/odds_service.py:214-320, 1291-1365`, `backend/services/market_service.py:4275-4355`, `backend/core/totals_quote.py:7-58`.

## Dampak database lokal

Query dilakukan terhadap `football.db` dengan `sqlite3 -readonly`.

| Cohort | Rows | Observasi unik `(match, direction, line)` |
|---|---:|---:|
| Semua evidence O/U | 83 | 65 |
| Entry strict pre-kickoff | 43 | 38 |
| Eligible settled strict | 0 | 0 |

Temuan tambahan:

- 12 row `VALID` berasal dari 8 observasi unik tetapi dibuat setelah kickoff.
- 18 row adalah duplikat di atas row pertama per `(match, direction, line)`; bahkan cohort pre-kickoff strict masih memiliki 5 row duplikat.
- 55 row entry `VALID` semuanya masih `closing_status=PENDING` dan `settlement_status=PENDING`.
- 81 dari 83 row terkait match yang sudah `finished`; 55 entry valid di antaranya masih belum memiliki close.

Contoh nyata OU-01: match 23567 kickoff `2026-08-04 00:00`, sedangkan row 31 serta 38--41 dibuat `15:16`--`15:45` setelah match selesai. Semua memakai entry snapshot `2026-08-03 15:46` dan tetap `VALID`.

**Interpretasi:** tidak ada dasar data untuk mengklaim ROI, book-CLV, atau calibration O/U saat ini. Menghitungnya dari table yang ada akan menggabungkan entry tidak valid, duplikasi, dan close yang belum ada.

## Audit operasional close runner

- `backend/tools/capture_ou_closing_odds.py` memang ada, tetapi runner hanya memproses close `PENDING`.
- README hanya mendokumentasikan cron AH (`capture_ah_closing_odds` setiap dua menit), tidak ada contoh cron O/U.
- `crontab -l` untuk user workspace mengembalikan `no crontab for egnooc`; folder log tidak memuat log khusus O/U close.

Hal ini membuktikan tidak ada scheduler O/U yang terlihat dari repository dan user crontab ini. Ini bukan bukti absolut bahwa scheduler eksternal tidak ada, tetapi cukup menjelaskan mengapa evidence lokal tidak pernah memperoleh close.

## Test suite saat ini

Command:

```bash
PYTHONPATH=. venv/bin/pytest -q tests/test_over_under_regressions.py tests/test_ou_forward_evaluation.py
```

Hasil: **17 passed**. Test yang ada melindungi exact quote dasar, no-cross-line value-bet, post-kickoff *quote timestamp*, dan settlement. Mereka belum mencakup capture time pasca-kickoff dengan snapshot lama, idempotensi, generic CLV non-main-line, raw-odds interpolation pada MinOdds, freshness per line, dan retry close.

## Prioritas tindak lanjut

| Prioritas | Perbaikan yang perlu direncanakan | Alasan |
|---|---|---|
| P0 | Tolak `captured_at >= kickoff`; dedup/idempotency entry; karantina row evidence tercemar | mencegah bukti performance palsu |
| P1 | Exact raw quote tunggal untuk MinOdds/AI/CLV; simpan snapshot ladder exact; freshness per selected line | menyamakan selection, execution, dan metrik |
| P2 | Retry missing quote sampai close window berakhir; pasang dan pantau cron O/U | menaikkan coverage close tanpa menciptakan data palsu |
| P2 | Simpan selector version/arm serta Best-Bet eligibility pada evidence | mencegah pencampuran cohort antar perubahan logic |

Sebelum P0 dan P1 selesai, tuning threshold lambda, GAP, atau confidence tidak direkomendasikan: perubahan model tidak dapat dievaluasi secara jujur dengan evidence saat ini.
