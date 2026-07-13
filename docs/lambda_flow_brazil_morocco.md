# Alur λ (Expected Goals) — Brazil vs Morocco (match 15771, FIFA World Cup)

Diagram transformasi λ dari xG mentah → angka final yang masuk ensemble.
**λ = ekspektasi gol satu tim.** Setiap kotak mengubah λ; angka di kanan = nilai sesudah tahap itu.

```
                         BRAZIL (home)            MOROCCO (away)
                         ─────────────            ──────────────

┌─────────────────────────────────────────────────────────────────────┐
│ 1. xG/match (EuroBlend: WC + National Team)                           │
│    sumber: stats musim, gabung 2 kompetisi                            │
│                              1.347                     1.921          │
└─────────────────────────────────────────────────────────────────────┘
                              │                          │
                              ▼                          ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 2. OPPONENT-ADJUST  (xG sendiri  ×  xGA lawan)                        │
│    Brazil ditekan def Morocco (xGA 0.417 = elite)                     │
│    Morocco diuntungkan def Brazil (xGA 0.864 = lebih bocor)           │
│                              1.078  ◄── turun         1.546  ◄── naik │
└─────────────────────────────────────────────────────────────────────┘
                              │                          │
                              ▼                          ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 3. PLAYER MODULE  (×multiplier, cap ±5%, ACTIVE)                      │
│    Brazil XI sedikit di bawah baseline (att_δz −0.03) ×0.9984         │
│    Morocco XI di atas baseline       (att_δz +0.32)  ×1.0162          │
│                              1.076                     1.571          │
└─────────────────────────────────────────────────────────────────────┘
                              │                          │
                              ▼                          ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 4. NT-SHRINK 10%  (tarik ke mean — variansi NT tinggi)               │
│                              1.10                      1.55           │
└─────────────────────────────────────────────────────────────────────┘
                              │                          │
                              ▼                          ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 5. DC-NT RATINGS BLEND  (w=0.75)                                      │
│    λ = 0.25·λ_lama + 0.75·λ_DC                                        │
│                                                                       │
│    DC-NT rating (opponent-adjusted, lintas-konfederasi):             │
│      Brazil [CONMEBOL]  att=1.264  def=0.952  → λ_DC = 0.779         │
│      Morocco[CAF]       att=0.828  def=1.423  → λ_DC = 0.807         │
│      att Brazil unggul, TAPI def Morocco unggul lebih besar          │
│      → saling kanselasi → NYARIS IMBANG, tipis ke Morocco            │
│                                                                       │
│                              0.860  ◄── turun        0.993  ◄── naik │
│                         ┌────────────────────────────────────────┐   │
│                         │  ⚖️  MODEL CONDONG MOROCCO / DRAW        │   │
│                         └────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────────┘
                              │                          │
                              ▼                          ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 6. ⚠️  NT-MARKET-ANCHOR GUARD  (cross-confederation divergence)       │
│                                                                       │
│    DC-NT arah = AWAY (Morocco)                                        │
│    Pasar arah  = HOME (Brazil), lead +40.8pp  ◄── DIVERGEN BESAR     │
│                                                                       │
│    → data NT lintas-konfederasi tipis & tak reliabel                  │
│    → ANCHOR λ ke pasar: mkt=(1.54, 0.76), shrink w=0.75               │
│                                                                       │
│                              1.369  ◄── naik         0.815  ◄── turun │
│                         ┌────────────────────────────────────────┐   │
│                         │  📌 λ DITARIK BALIK KE ARAH PASAR (BRA)  │   │
│                         └────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────────────┘
                              │                          │
                              ▼                          ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 7. ENSEMBLE  (NegBinomial + Poisson + Dixon-Coles τ)                  │
│            λ final = 1.369 / 0.815                                     │
│                                                                       │
│            1X2:  Home 51.2%  |  Draw 25.0%  |  Away 23.7%             │
│            BTTS Yes 40.2%    |  P(Over 2.5) ≈ 38% → blend GAP → Under │
└─────────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────────────┐
│ 8. MARKET SELECTION + GUARD OUTPUT                                     │
│    • LLM (gpt-4o-mini) kasih ARAH → Home, AGREE dgn Poisson           │
│    • edge sisi Brazil hampir semua NEGATIF (−5% s/d −7%)              │
│      → tak ada value di favorit                                        │
│    • NT-XConf guard: conf cap 0.55, value-bet SUPPRESS, best-bet NULL │
│                                                                       │
│    HASIL: 6 prediksi tersimpan, Value bets = 0, Best Bet = —          │
└─────────────────────────────────────────────────────────────────────┘
```

## Ringkasan pergerakan λ

| Tahap | λ Brazil | λ Morocco | Siapa diunggulkan |
|-------|---------:|----------:|-------------------|
| 1. xG/match | 1.347 | 1.921 | Morocco (mentah) |
| 2. Opponent-adjust | 1.078 | 1.546 | Morocco |
| 3. Player module | 1.076 | 1.571 | Morocco |
| 4. NT-shrink | 1.10 | 1.55 | Morocco |
| 5. **DC-NT blend** | 0.860 | 0.993 | **Morocco (tipis)** |
| 6. **Market-anchor** | **1.369** | **0.815** | **Brazil (balik ke pasar)** |
| 7. Ensemble | 1.369 | 0.815 | Brazil 51.2% |

## Inti yang mau ditekankan

Tahap **1–5 konsisten condong ke Morocco** (pertahanan Morocco elite menetralkan
serangan Brazil — terutama terlihat di DC-NT: att Brazil 1.264 vs def Morocco 1.423).

Tahap **6 membalik arah** karena model **sangat berbeda dari pasar** (+40.8pp) di
match NT lintas-konfederasi — rezim di mana data model tipis/tak teruji. Guard memilih
**percaya pasar** (anchor λ) + **menahan tangan** (suppress value-bet, null best-bet).

> Pesannya: ini bukan model gagal — ini model yang **tahu kapan dia tidak tahu**.
> Brazil vs Morocco = jebakan klasik reputasi-vs-angka, dan sistem sengaja tak bertaruh.
