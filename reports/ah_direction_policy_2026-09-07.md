# Arah AH mengikuti margin model (`model_margin_direction_v1`) — 7 September 2026

Tindak lanjut `reports/ah_diagnosis_2026-09-06.md`. Concern yang diperbaiki: **aturan
sering memilih underdog ketika model melihat laga seimbang.**

## Yang salah

`market_service._python_select_markets` memakai `_AH_MARGIN_THRESH = 0.50`: bila
`|expected_margin| < 0,50`, sisi AH **dibalik** ke tim yang menurut model LEBIH LEMAH,
dengan garis positif sebagai "draw safety". Di cohort 6 September, **32 dari 49** pilihan
lahir dari cabang itu, dan proteksi +0,25 hanya membayar setengah saat seri — tim yang
kalah satu gol tetap kalah penuh.

Keberatan metodologisnya bukan soal hit-rate: margin kecil adalah **ketidakpastian**, bukan
bukti bahwa tim lawan menawarkan nilai. Membalik sisi memperlakukan ketiadaan sinyal sebagai
sinyal ke arah berlawanan.

## Yang diubah

Arah AH kini mengikuti tanda margin model — margin positif → Home, negatif → Away, selalu
sebagai favorit (garis negatif). Margin **nol atau tak-finit** tidak menghasilkan rekomendasi:
`direction_available=False` → AH di-gate (conf 0,52) + hard-exclude dari best-bet dengan
alasan `AH_NO_DIRECTIONAL_ADVANTAGE`. Seleksi garis, syarat kuotasi eksak, dan seluruh gate
ekonomi/struktural di bawahnya **tidak disentuh**.

Arm lama dipertahankan sebagai `ah_direction_policy="legacy_underdog_diagnostic"` dan hanya
bisa dijalankan dengan `legacy_diagnostic_authorized=True` — pola yang SUDAH ada di repo ini
untuk `one_x_two_policy_mode == "legacy"`. Ini **arm diagnostik, bukan killswitch produksi**:
ia ada supaya counterfactual bisa direplay, bukan supaya kebijakan lama bisa dihidupkan lagi
diam-diam lewat `.env`.

## Verifikasi

- `tests/test_ah_direction_policy.py` (16 kasus setelah parametrization) + seluruh test AH: **158 pass**.
- **Suite penuh menemukan 2 regresi yang test ber-nama-AH TIDAK menangkap.** Baseline
  `market_service.py` versi HEAD: 8 gagal; dengan perubahan: 10. Dua tambahannya
  `test_1x2_contracts.py::test_draw_top_1x2_fix_keeps_handicap_side_policies_independent`
  dan `test_spt_boost_and_sdm_direction.py::test_sdm_reports_bet_side_separately_from_strength`
  — dua-duanya meng-encode perilaku underdog lama sebagai literal, jadi ini **supersession,
  bukan bug**. Keduanya diperbarui dengan kasus divergen direplay lewat arm diagnostik supaya
  kontrol diskriminatifnya tidak jadi vacuous (di arm produksi `ah_side` dan arah kekuatan
  kini selalu sama, sehingga "kebetulan sama" tak bisa dibedakan dari "dilaporkan terpisah").
  Sisa 8 kegagalan terverifikasi PRE-EXISTING lewat replay di `market_service.py` versi HEAD.
  Sesudah keduanya diperbaiki: **3794 pass, 8 fail, 3 skip** — persis 8 pre-existing itu.
  **Pelajarannya**: menjalankan hanya test ber-nama pasar yang diubah tidak cukup — dua test
  yang paling terdampak justru bernama `1x2` dan `sdm`.
- Replay berpasangan read-only (`reports/diagnostics/replay_ah_direction_20260907.py`,
  hasil di `reports/ah_direction_replay_2026-09-07.json`): 49 fixture, input selector
  IDENTIK per arm, tanpa LLM, tanpa tulis DB.
- **Kontrol yang menentukan**: `strong_margin_changed = 0` — nol pilihan berubah di
  `|margin| ≥ 0,50`. Perubahan benar-benar terbatas pada cabang yang jadi concern.

### Kartu AH (49 fixture)

| Arm | Menang | Kalah | ½ menang | ½ kalah | ROI @kuotasi |
|---|---:|---:|---:|---:|---:|
| legacy (underdog) | 15 | 23 | 7 | 4 | −25,2% |
| model_margin_direction_v1 | 26 | 12 | 0 | 11 | +6,4% |

Hitungan settlement mencakup 49 fixture; ROI memakai 48 fixture dengan odds eksak.
Sisi berubah di 32 fixture. Di subset itu ROI −26,2% → +22,7%.

### Kandidat best bet Python sebelum seleksi final

Koreksi audit 8 September: tabel ini berasal dari keluaran `_python_select_markets`,
bukan best bet yang diterbitkan. Replay tidak menjalankan pembentukan kandidat enam
kartu maupun selector DeepSeek final. Angka ini tidak mengukur coverage atau hasil
best bet produksi.

| Arm | Kandidat AH | Menang | Kalah | Tanpa kandidat |
|---|---:|---:|---:|---:|
| legacy | 9 | 14 | 16 | 19 |
| model_margin_direction_v1 | 5 | 17 | 12 | 20 |

**Kandidat Python berubah di 8 dari 49 (16%)**. Dampak pada pilihan final belum direplay.

### Batas bukti — baca ini sebelum mengutip angka di atas

Ini **replay deskriptif retrospektif**, bukan validasi forward: satu hari, satu campuran liga,
n=49 (kandidat Python n=29–30). Tak ada threshold yang dipilih dari data ini — perubahannya prinsipil
(arah mengikuti model), bukan hasil pencarian parameter, dan itulah satu-satunya alasan angka
in-sample ini boleh ditampilkan sama sekali.

Yang paling perlu disadari: pada subset **ungated di KEDUA arm** (n=20, apple-to-apple penuh)
**dua-duanya masih rugi** — −27,4% vs −10,1%. Keunggulan headline sebagian datang dari baris
yang legacy-nya ter-gate sementara arm baru tidak. Jadi klaim yang didukung bukti adalah
*"pembalikan otomatis ke lawan arah margin telah dihapus"*. Data ini belum
membuktikan bahwa arah baru selalu lebih tepat atau AH akan menghasilkan profit.

## Konsekuensi yang DISENGAJA

1. **AH kini hanya bisa merekomendasikan garis negatif.** Seluruh cabang kandidat garis positif
   (+0,25 … +2,75) hanya terjangkau lewat arm diagnostik. Kode itu **sengaja tidak dihapus** —
   ia bahan replay counterfactual (preseden: math garis 0 di `EU_LINE0_LEGACY`).
2. **6 dari 12 entri `_AH_PRIOR` jadi tak terjangkau** (semua entri `+`). Yang menanggung beban
   seleksi BB kini enam entri garis negatif saja.
3. **`cai_ah_underdog_boost` dorman** — `is_ah_fav` selalu True di arm produksi, jadi cabang
   boost underdog tak pernah tereksekusi. Begitu pula Gate NT-1 (khusus garis positif Away).
4. **Beban `AWAY_MINUS_QUARTER` melonjak 8 → 26 dari 49.** Exclusion `Away -0.25` (2026-08-07)
   dulu menyaring garis yang jarang terpilih; kini ia garis Away default di setiap laga seimbang.
   **Estimasi 53,1% yang jadi dasarnya diukur di distribusi seleksi LAMA** — populasinya sudah
   bergeser, jadi angka itu perlu diukur ulang di korpus pasca-cutover sebelum dipercaya lagi.

## Yang MASIH terbuka (sengaja tidak dikerjakan di sini)

- **Counterfactual FwB kini berbentuk legacy.** `_llm_is_fav = not _margin_is_fav`, dan
  `_margin_is_fav` selalu True di arm produksi → shadow selalu mencatat kontrak LLM di **+0,25**,
  garis yang kebijakan sekarang tak akan pernah pilih. Shadow-nya tak menyentuh produksi, tapi
  **data yang dikumpulkannya jadi salah-spesifikasi**: ia mengukur "seandainya flip ke underdog
  LLM", bukan "seandainya flip ke sisi LLM sebagai favorit". Ini kelas alat-ukur-gagal-senyap
  yang berulang di repo ini; perbaikannya keputusan tersendiri.
- **Band 0,10–0,50 kini tanpa perlakuan khusus sama sekali.** Fix ini menghentikan PEMBALIKAN,
  bukan menambahkan "jangan taruhan saat margin ≈ nol". Yang sudah ada hanyalah cap confidence
  `|margin| < 0,10 → conf ≤ 0,57` dan boost `|margin| ≥ 0,50`; di antaranya — persis band yang
  dulu memicu pembalikan — tak ada cap maupun boost, jadi kontrak dipasang dengan confidence
  penuh atas margin yang model sendiri anggap tipis. Doktrin repo (*suppress-not-flip*) mendukung
  deadband → no-bet di band itu, tapi itu mengubah coverage dan harus diputuskan eksplisit,
  bukan jadi efek samping perbaikan arah.
- **Kekuatan relatif model belum diaudit.** `ah_diagnosis_2026-09-06.md` mencatat cabang favorit
  pun salah (JEF–Gamba, Arsenal–Chelsea). Fix ini memperbaiki ATURAN ARAH, bukan estimasi λ yang
  memberi makan arah itu.
- **Test quarantine FwB kini hanya di arm legacy.** `test_fwb_disagreement_flip_is_quarantined_as_shadow_not_production`
  dipindah ke arm diagnostik; invarian "flip FwB tak pernah masuk produksi" belum punya kontrol
  di arm default. Fixture-nya tak bisa dipakai apa adanya — di arm produksi edge-nya negatif
  sehingga routing bucket 5-8% tak pernah tercapai dan shadow tak terbentuk; butuh ladder baru
  yang mendaratkan edge di bucket itu.

## Pemisahan korpus berdasarkan versi

Gunakan penanda versi tersimpan sebagai dasar pemisahan; tanggal commit saja tidak
membuktikan kapan proses produksi memuat kode baru. Baris dari kebijakan lama
memakai aturan arah yang berbeda dan didominasi garis positif. Jangan campur lintas-cutover saat refit `_AH_PRIOR`/Platt; jangan recompute retro
(reasoning baris lama benar untuk aturan yang berlaku saat itu). Penanda per baris:
`asian_handicap.direction_policy_version`, ikut tersimpan di feature snapshot sebagai
`ah_direction_policy_version`.

## Verifikasi lanjutan — 8 September 2026

- Suite terarah 11 berkas (arah/quote/gate AH, kontrak 1X2, SPT/SDM, serta best bet
  enam kartu): **106 passed, 1 failed, 2 skipped**.
- Kegagalan `test_spt_boost_still_raises_when_below_ceiling` menghasilkan confidence
  BTTS 0,559 pada kedua payload. Kasus yang sama juga gagal dengan
  `market_service.py` dari parent commit `52f2209^`, dimuat dalam proses terpisah
  tanpa mengganti berkas workspace. Ini kegagalan yang sudah ada sebelum fix AH;
  suite tidak diklaim sepenuhnya hijau.
- Replay dijalankan ulang: baseline cocok **49/49**, sisi berubah **32/49**, dan
  `strong_margin_changed=0`. Nilai settlement/ROI tidak berubah setelah koreksi label
  kandidat Python; tidak ada pemanggilan LLM atau penulisan DB.
- Protokol observasi terpisah tersimpan di
  `reports/experiments/ah_model_margin_direction_v1.json`: **9–29 September WIB**
  (akhir eksklusif 30 September), dengan hash kode/config/artifact dibekukan.
  Penanda versi dan hash tersimpan menentukan cohort, bukan sekadar tanggal commit.
  Manifest eksperimen sebelumnya dipertahankan. Protokol ini belum memasang job
  evaluasi otomatis baru; hasil baru dapat dinilai setelah pertandingan selesai.
