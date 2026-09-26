# Arm seleksi O/U — dokumentasi & rollback

**Tanggal:** 2026-09-25 · **Sumber:** audit forward + A/B paired replay O/U

## Ringkasan keputusan

- **Arm 2 `OU_EDGE_FLOOR=-999` → AKTIF.** Snapshot paired (−16.5%→−3.3%) **dan** korpus
  maksimal (−8.4%→−1.9%) SEPAKAT: edge-floor merugikan.
- **Arm 1 `OU_SUPPRESS_LINES=3.5` → AKTIF (revisi).** Snapshot paired (n=55) netral,
  tapi **korpus maksimal (n=4312/odds 473)** menunjukkan 3.5 rugi (Under −26% baseline,
  −10.9% unfloor) → abstain-3.5 menolong. Kombinasi keduanya ≈ **+3.2%** (2.5-only unfloor).
- **Arm 4 `OU_LEAGUE_BLOCK` → AKTIF (2026-09-26).** Blokir O/U best-bet liga
  anti-predictive. Korpus: pick terblokir win **47.9%** (n=140) vs portofolio 65.0%;
  arm menaikkan win 65.0→65.6%, ROI −8.4→−7.3%, Brier 0.2260→0.2235. Isi aktif:
  `MLS,Liga 1 Peru,Russian Premier League` (Scottish 54.3% **tidak** diblokir).
  Stack penuh arm2+arm1+arm4 di korpus → ROI **+4.2%** (dari S2 +3.2%).

## Arm 4 — `OU_LEAGUE_BLOCK` (liga anti-predictive)

Diimplementasikan 2026-09-25 di `market_service.py` (konstanta `_OU_LEAGUE_BLOCK_CFG` +
gate `_ou_league_blocked`, log `[OU-LeagueBlock]`, marker `[GATED: OU-LeagueBlock...]`).
Semantik **ABSTAIN** (conf 0.52, keluar best_bet), TIDAK mengubah pick/garis.

Diagnosa liga lemah (korpus): λ miscalibrated (bias 2–4× liga kuat) → mismatch arah.
- MLS 49.2% (bias λ −0.45; non-gated 45.5%); Liga 1 Peru 43.3% (Over-win 14.3%);
  Russian 50.0% (+0.35); Scottish 52.1% (marginal → jangan blokir).

A/B: `--league-block` di `ou_arm_ab_replay.py` (snapshot) + `ou_ab_leagueblock` (korpus).
Snapshot n=83 hanya memblokir 4 pick (kebetulan profit) → **tak bisa memutuskan**; korpus
(n=140 terblokir) yang menentukan.

ROLLBACK: kosongkan `OU_LEAGUE_BLOCK` di `.env` lalu restart backend.

**Aktivasi (2026-09-26):** baris `.env` + reload worker (`--reload` memuat ulang saat file
`.py` berubah → `load_dotenv` membaca ulang `.env`). Verifikasi live via `POST /api/eval/toggle`
→ `current.ou_league_block = ["liga 1 peru","mls","russian premier league"]`. E2E **MLS 46499**
(Portland 5-4 Minnesota): `reasoning` memuat
`[GATED: OU-LeagueBlock: liga 'MLS' diblokir arm (abstain; audit 2026-09-25 non-gated win <50%)]`,
`best_bet=None`. `/eval/toggle` kini juga menerima `ou_league_block` + `ou_suppress_lines` (live,
tanpa restart).

**Gotcha operasional:** shell env sesi ini sudah mengekspor `OU_SUPPRESS_LINES=3.5` +
`OU_EDGE_FLOOR=-999`, dan `find_dotenv()` dari luar repo mengembalikan `''` → skrip scratch
di `/tmp` HARUS memakai `load_dotenv("/abs/path/.env")`, bukan `load_dotenv()`, atau arm
`.env` (mis. `OU_LEAGUE_BLOCK`) tak ikut termuat.

## Korpus maksimal (n=4312; odds 473) — imputasi reasoning via `ou_ab_corpus.py`

| portofolio | n | win | ROI | Brier |
|---|---|---|---|---|
| baseline terbit (non-gated) | 3768 | 65.0% | −8.4% (n247) | 0.2260 |
| arm unfloor (semua) | 4312 | 65.8% | **−1.9%** (n473) | 0.2243 |
| arm abstain-3.5 | 2013 | 60.6% | −3.5% (n185) | 0.2398 |
| **unfloor + abstain-3.5 (2.5-only unfloored)** | ~1350 | — | **+3.2%** (n307) | — |

Per garis × arah (ROI): 2.5 Over −8.7%→**+1.5%** (unfloor); 2.5 Under +9.5%→+9.6%;
**3.5 Over −14.5%**; **3.5 Under −26.0%→−10.9%**. → 2.5 = sumber profit, 3.5 = sumber rugi.

**Limitasi korpus**: imputasi (bukan recompute), ROI hanya 473/4312 ber-odds, window
Mar–Sep (regim campur). Snapshot paired (metode lebih bersih) hanya n=83 → kontroversi
3.5 belum terselesaikan oleh metode terbersih.

## Ringkasan lama (revisi)

## Konteks temuan awal (forward)

- ROI forward O/U negatif; terbelah per garis: 3.5 Over −14.5% / 3.5 Under −11.0%;
  2.5 Over +3.3% / Under +5.8%.
- Gate (edge-floor) anti-selektif: pick di-gate menang (74.7%/+9.7%) vs ungated
  (53.1%/−11.7%). Zona DCI-penalty (0.55–0.65) justru paling untung (+26.3%).

## A/B PARIED REPLAY (bukti utama)

Tool: `backend/tools/ou_arm_ab_replay.py` — menjalankan selektor MENTAH
(`_python_select_markets.__wrapped__`) pada input beku `ou_replay_snapshots` untuk
**baseline vs arm pada match yang sama**, lalu settle vs hasil aktual → A/B sejati
(paired, bukan arm berurutan).

Hasil (n=83 settled; fidelity baseline cocok-published **76/83 = 92%**):

| arm | portofolio terbit (non-gated) | ROI | Brier |
|---|---|---|---|
| baseline (edge-floor 1.5) | n=49 | **−16.5%** | 0.2644 |
| **edge-floor −999 (Arm 2)** | n=67 | **−3.3%** | 0.2449 |
| suppress-3.5 re-route | n=— | −11.6% (pick berubah 21) | 0.2462 |
| suppress-3.5 abstain | n=39 | −18.2% | 0.2659 |

- **Arm 2 unggul** — menaikkan portofolio terbit −16.5% → −3.3% (paired, match sama).
- **Arm 1 gagal**: re-route 3.5→2.5 lebih buruk (−39.2% vs −15.2% pada 21 pick berubah);
  abstain pun tak menolong (−18.2% vs −16.5%).

## Arm 1 — `OU_SUPPRESS_LINES` (ROLLBACK)

Diimplementasikan sebagai **abstain** (gate pasca-scan: garis disupresi → conf 0.52,
`edge_floored`, exclude BB; **bukan** re-route). Terbukti **tidak menolong** → jangan
diaktifkan. Kode/flag tetap ada (default off); test: `test_ou_suppress_lines_abstains_without_rerouting`.

## Arm 2 — `OU_EDGE_FLOOR=-999` (AKTIF)

Mematikan edge-floor sepenuhnya (`-999`). Semantik terverifikasi: `0` masih mem-floor
edge negatif (conf 0.52); `-999` tak mem-floor apa pun.

**Aktivasi:** `.env` `OU_EDGE_FLOOR=-999` + **restart backend**.
**Rollback:** comment baris → restart (default 1.5). Tidak ada perubahan kode.

## Arm 3 (kandidat) — `OU_PROB_SOURCE=blend`

Sumber probabilitas O2.5 yang DILAPORKAN = GAP blend (temuan Fase 0: blend Brier lebih
baik dari model & pasar pada target o25). Default `ensemble` (perilaku lama).
Diterapkan di `_score_line`/`_p_o25_default` untuk garis 2.5.

A/B paired (baseline = Arm 2 aktif):

| | portofolio terbit | win | ROI | Brier |
|---|---|---|---|---|
| Arm 2 (baseline) | n=67 | 62.7% | −3.3% | 0.2449 |
| Arm 2 + blend | n=67 | 65.7% | **+2.3%** | 0.2570 |

→ **Bukti campuran**: ROI membaik (−3.3% → +2.3%) tapi **Brier memburuk** (0.2449 → 0.2570).
Jangan di-stack di atas Arm 2 sekarang (menghindari confounding); uji sebagai arm
**terpisah** setelah Arm 2 terkumpul. Flag `OU_PROB_SOURCE` (default `ensemble`) commit;
test `test_ou_prob_source_blend_changes_reported_probability`.

## Verifikasi arm AKTIF (jangan pakai /proc!)

`/proc/<pid>/environ` tak menampilkan variabel runtime (`load_dotenv` menulis di luar
blok env awal). Uji benar:
```
venv/bin/python -c "import backend.api.routes; from backend.services import market_service as ms; print(ms._OU_EDGE_FLOOR_CFG)"
# -> -999.0 bila Arm 2 termuat
```

## Monitor & runbook

```
venv/bin/python -m backend.tools.ou_arm_monitor --since <ISO>   # ROI/Brier forward + progres
venv/bin/python -m backend.tools.ou_arm_ab_replay               # A/B paired snapshots
venv/bin/python -m backend.tools.ou_arm_ab_replay --arm-lines "" --edge-floor -999
```

Runbook:
1. **Arm 2** aktif → akumulasi forward (n≥300) + pantau monitor; bandingkan vs baseline pra-arm.
2. Konfirmasi dengan `ou_arm_ab_replay` saat snapshot baru menumpuk.
3. Promosi permanen hanya bila menang di sampel **beku**.

## Caveat jujur

- n A/B = 83 (snapshot bulan Sep); window pendek → arah jelas, magnitude noise.
- Tak ada A/B shadow live; `ou_arm_ab_replay` menguji pada **input beku** dan
  **mem-bypass guard versi** `ou_replay_service.replay()` (code/config berubah) —
  layak sebagai A/B eksploratif, bukan bukti final.
- Un-flooring mempublikasikan pick ber-edge rendah/negatif; portofolio tetap **negatif
  (−3.3%)** → ini pemulihan sebagian, bukan strategi profit. Sinyal edge jelas tak
  layak dipercaya (konsisten dengan Brier model > pasar di musim baru).
