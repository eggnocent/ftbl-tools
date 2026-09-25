# Arm seleksi O/U — dokumentasi & rollback

**Tanggal:** 2026-09-25 · **Sumber:** audit forward end-to-end O/U (window 2026-08-02..09-20)

## Konteks temuan

- **ROI forward O/U negatif (−1.4% semua; −11.0% published/ungated).**
- **Terbelah tajam per garis** (forward ber-odds, n=386):

  | garis | arah | n | ROI |
  |---|---|---|---|
  | 2.5 | Over | 206 | +3.3% |
  | 2.5 | Under | 50 | +5.8% |
  | 3.5 | Over | 16 | −14.5% |
  | 3.5 | Under | 114 | −11.0% |

  → **Seluruh kerugian forward berasal dari garis 3.5**; garis 2.5 profit.
- **Inversi edge spesifik di 3.5** (korpus panjang n=2074): win turun 71.9% (edge<0)
  → 47.8% (edge≥12); line-2.5 datar ~60%. Artinya `edge` model **anti-prediktif di 3.5**.
- **Edge-floor gate anti-selektif**: pick yang di-floor/digate justru menang
  (gated 74.7%/+9.7% vs ungated 53.1%/−11.7%).
- **Brier model O/U lebih buruk dari pasar di musim baru** (2026-2027: 0.2546 vs
  0.2411, line-2.5) → anchor ke pasar monoton lebih baik; λ-shrink membantu tapi
  kalah dari anchor.

## Arm 1 — `OU_SUPPRESS_LINES=3.5` (AKTIF)

Menghapus garis 3.5 dari kandidat line-scan O/U (Pass 1 & Pass 2).

**Bukti simulasi forward:** ROI −1.4% → **+3.8%** (published: −11.0% → −5.2%).

**Aktivasi:** baris `OU_SUPPRESS_LINES=3.5` di `.env` (sudah dipasang). Perlu
**restart backend** (uvicorn `--reload` tidak selalu memuat ulang `.env`).

**Rollback:** hapus/comment baris `OU_SUPPRESS_LINES` di `.env` → restart. Tidak ada
perubahan kode (flag default `""` = perilaku lama).

## Arm 2 — `OU_EDGE_FLOOR` (BELUM aktif — uji terpisah)

- `OU_EDGE_FLOOR=0` → hanya menahan edge **negatif** (floor 1.5 lama dihapus untuk
  edge positif kecil).
- `OU_EDGE_FLOOR=-999` → **matikan floor sepenuhnya** (uji penuh hipotesis inversi:
  pick ber-edge rendah/negatif justru menang di window ini).

**Aktivasi:** un-comment `# OU_EDGE_FLOOR=-999` di `.env` → restart.
**Rollback:** comment/hapus baris → restart (default 1.5).
**Catatan:** jalankan **terpisah** dari Arm 1 agar efeknya bisa diatribusikan.

## Cara restart backend

```
# di terminal tempat uvicorn jalan (port 8001):
Ctrl-C
venv/bin/uvicorn backend.main:app --reload --port 8001
```

## Caveat (jujur)

- Window forward pendek (7 minggu); n Arm 1 = 256, Arm 2 bucket = 10–60 → **arah jelas,
  magnitude noise.**
- **Tidak ada infrastruktur A/B shadow** — tabel forward hanya mencatat pick aktual
  dengan label `selector_arm` (versi), bukan dua arm paralel. Jadi akumulasi = arm
  tunggal berurutan, bukan A/B terkontrol. Untuk A/B sejati butuh shadow arm terpisah.
- Observational: set "gated" didefinisikan oleh edge rendah → pemenangnya bisa efek
  seleksi, bukan kausal murni.

## Rencana pengukuran

1. Jalankan Arm 1; akumulasi row forward baru sampai **n ≥ 300 per arm**.
2. Bandingkan ROI/Brier forward Arm 1 vs baseline pra-arm (window setara).
3. Baru evaluasi Arm 2 (`OU_EDGE_FLOOR`) sebagai uji terpisah.
4. Promosi permanen hanya bila menang di sampel **beku** (bukan yang dipakai tuning).
