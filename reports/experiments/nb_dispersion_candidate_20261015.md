# Kandidat dispersi-tim (lanjutan NB guard) — 20261015

Metodologi identik harness `nb_guard_walkforward_20261015` (kohort, fold, metrik). Yang baru:
kandidat `F` memakai dispersi tim sendiri (`var_goals_overall / avg_goals_for`) dikalikan λ sisi,
bukan φ populasi datar; φ_pop hanya dipakai sebagai lantai/target shrinkage. Semua input dibaca
dari payload beku (PIT-safe).

## Hasil (statis, seluruh kohort)

| kandidat | Primer n=281 | Sekunder n=301 |
|---|---|---|
| A_status_quo | LL=1.9870; Br=0.8457; BTTS=0.2668; P→NB=0; z=0.037/1.168 | LL=2.0222; Br=0.8539; BTTS=0.2750; P→NB=0; z=0.022/1.239 |
| B_floor_phi_1.10 | LL=1.9782; Br=0.8438; BTTS=0.2669; P→NB=107; z=0.036/1.085 | LL=2.0104; Br=0.8515; BTTS=0.2745; P→NB=119; z=0.021/1.151 |
| B_floor_phi_1.25 | LL=1.9777; Br=0.8437; BTTS=0.2675; P→NB=107; z=0.035/1.057 | LL=2.0088; Br=0.8511; BTTS=0.2746; P→NB=119; z=0.021/1.119 |
| B_floor_phi_1.40 | LL=1.9785; Br=0.8437; BTTS=0.2683; P→NB=107; z=0.034/1.030 | LL=2.0083; Br=0.8508; BTTS=0.2748; P→NB=119; z=0.020/1.089 |
| F_team_phipop_1.10_k_0 | LL=1.9826; Br=0.8447; BTTS=0.2664; P→NB=13; z=0.038/1.152 | LL=2.0177; Br=0.8528; BTTS=0.2745; P→NB=17; z=0.023/1.223 |
| F_team_phipop_1.10_k_3 | LL=1.9830; Br=0.8448; BTTS=0.2664; P→NB=13; z=0.038/1.154 | LL=2.0181; Br=0.8530; BTTS=0.2745; P→NB=17; z=0.023/1.225 |
| F_team_phipop_1.10_k_8 | LL=1.9824; Br=0.8448; BTTS=0.2663; P→NB=16; z=0.038/1.154 | LL=2.0176; Br=0.8529; BTTS=0.2744; P→NB=20; z=0.023/1.225 |
| F_team_phipop_1.10_k_20 | LL=1.9826; Br=0.8448; BTTS=0.2661; P→NB=30; z=0.038/1.153 | LL=2.0174; Br=0.8528; BTTS=0.2741; P→NB=36; z=0.023/1.223 |
| F_team_phipop_1.25_k_0 | LL=1.9826; Br=0.8447; BTTS=0.2664; P→NB=13; z=0.038/1.152 | LL=2.0177; Br=0.8528; BTTS=0.2745; P→NB=17; z=0.023/1.223 |
| F_team_phipop_1.25_k_3 | LL=1.9816; Br=0.8446; BTTS=0.2662; P→NB=16; z=0.039/1.149 | LL=2.0166; Br=0.8527; BTTS=0.2743; P→NB=20; z=0.024/1.220 |
| F_team_phipop_1.25_k_8 | LL=1.9813; Br=0.8445; BTTS=0.2659; P→NB=30; z=0.039/1.144 | LL=2.0158; Br=0.8524; BTTS=0.2738; P→NB=36; z=0.024/1.213 |
| F_team_phipop_1.25_k_20 | LL=1.9812; Br=0.8444; BTTS=0.2664; P→NB=73; z=0.038/1.129 | LL=2.0151; Br=0.8521; BTTS=0.2738; P→NB=83; z=0.024/1.197 |
| WALK_FORWARD_best_of_grid | LL=1.9802; Br=0.8440; BTTS=0.2686; P→NB=103; z=0.034/1.045 | LL=2.0096; Br=0.8511; BTTS=0.2757; P→NB=115; z=0.019/1.099 |

## Diagnostik trigger (λ ≥ var, kondisi repair 'Cacat #5')

- Primer: λ≥var di **112/281** baris (kedua sisi 54); per grup: cup=8/15, domestic=104/266; baris ber-anchor NT: 0
- Sekunder: λ≥var di **124/301** baris (kedua sisi 60); per grup: cup=8/15, domestic=116/286; baris ber-anchor NT: 0

## Dispersi tim sendiri per ukuran sampel (Primer, φ=var_o/avg_goals)

| n (dipotong ≤10) | jml | p10 | median | p90 |
|---|---:|---:|---:|---:|
| 1 | 1 | 1.403 | 1.403 | 1.403 |
| 4 | 29 | 0.207 | 0.72 | 2.101 |
| 5 | 6 | 0.181 | 1.221 | 2.372 |
| 6 | 29 | 0.341 | 0.862 | 1.594 |
| 7 | 28 | 0.436 | 0.932 | 1.897 |
| 8 | 18 | 0.348 | 0.826 | 1.344 |
| 9 | 26 | 0.626 | 1.02 | 1.47 |
| 10 | 96 | 0.544 | 0.906 | 1.448 |

## Reliability klaim biner O/U (walk-forward terbaik)

### Primer

| band | n | pred | hit |
|---|---:|---:|---:|
| 0.50-0.55 | 58 | 0.5264 | 0.5517 |
| 0.55-0.6 | 80 | 0.5739 | 0.575 |
| 0.60-0.65 | 80 | 0.6242 | 0.625 |
| 0.65-0.7 | 70 | 0.6726 | 0.6571 |
| 0.70-0.75 | 62 | 0.725 | 0.5968 |
| 0.75-+ | 80 | 0.8072 | 0.6125 |

fold pilihan: `{"A_status_quo_no_prior": 5, "B_floor_phi_1.25": 92, "B_floor_phi_1.40": 184}`

### Sekunder

| band | n | pred | hit |
|---|---:|---:|---:|
| 0.50-0.55 | 62 | 0.5258 | 0.5484 |
| 0.55-0.6 | 88 | 0.574 | 0.5795 |
| 0.60-0.65 | 88 | 0.6245 | 0.6023 |
| 0.65-0.7 | 72 | 0.6725 | 0.6667 |
| 0.70-0.75 | 72 | 0.7243 | 0.5139 |
| 0.75-+ | 80 | 0.8071 | 0.6125 |

fold pilihan: `{"A_status_quo_no_prior": 5, "B_floor_phi_1.25": 61, "B_floor_phi_1.40": 235}`


## Bootstrap (berpasangan, clustered per fixture, walk-forward terbaik)

```json
{
  "primary": {
    "total_logloss": {
      "delta": -0.006785272138945301,
      "ci95": [
        -0.021726836754367058,
        0.007017387473265812
      ]
    },
    "total_brier": {
      "delta": -0.001720307097862102,
      "ci95": [
        -0.005093470122226628,
        0.001260364341272963
      ]
    },
    "btts_brier": {
      "delta": 0.0017594701644128132,
      "ci95": [
        -0.003454245551601421,
        0.006940519572953742
      ]
    }
  },
  "secondary": {
    "total_logloss": {
      "delta": -0.012533802379587204,
      "ci95": [
        -0.030498685286187606,
        0.0035229931732738288
      ]
    },
    "total_brier": {
      "delta": -0.0027527875403734175,
      "ci95": [
        -0.006149430301674751,
        0.000351268820067618
      ]
    },
    "btts_brier": {
      "delta": 0.0006951266829539514,
      "ci95": [
        -0.004783725490196075,
        0.006088221476510071
      ]
    }
  }
}
```

## Slice diskriminatif (walk-forward terbaik)

| kohort / slice | n | Δ LL | Δ Brier | Δ BTTS |
|---|---:|---:|---:|---:|
| Primer / n_lt_3 | 12 | 0.0000 | 0.0000 | 0.0000 |
| Primer / n_gte_3 | 253 | -0.0085 | -0.0021 | 0.0009 |
| Primer / tier_a | 162 | -0.0039 | 0.0002 | 0.0007 |
| Primer / tier_b | 101 | -0.0151 | -0.0055 | 0.0009 |
| Primer / market_implied_present | 276 | -0.0075 | -0.0019 | 0.0015 |
| Primer / market_implied_absent | 5 | 0.0277 | 0.0045 | 0.0176 |
| Sekunder / n_lt_3 | 12 | 0.0000 | 0.0000 | 0.0000 |
| Sekunder / n_gte_3 | 273 | -0.0147 | -0.0032 | -0.0002 |
| Sekunder / tier_a | 178 | -0.0105 | -0.0009 | -0.0002 |
| Sekunder / tier_b | 105 | -0.0206 | -0.0068 | -0.0005 |
| Sekunder / market_implied_present | 296 | -0.0133 | -0.0029 | 0.0004 |
| Sekunder / market_implied_absent | 5 | 0.0277 | 0.0045 | 0.0176 |

## Reproduce

```bash
PYTHONPATH=. ./venv/bin/python reports/experiments/nb_dispersion_candidate_20261015.py
```

Skrip ini memuat modul basis harness agen (`nb_guard_walkforward.py`, eksperimen
`nb_guard_walkforward_20261015`) dari `/tmp` bila ada, jika tidak dari salinan
`reports/experiments/nb_guard_walkforward_20261015_base.py` (verbatim). Status quo dan
kohort memakai seleksi yang sama; kandidat `B_floor_*` direproduksi di sini sebagai kontrol.
