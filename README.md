# Football Predictor

Aplikasi prediksi pertandingan sepakbola berbasis statistik + LLM. Menggabungkan model matematis (Poisson, Negative Binomial, Dixon-Coles, GAP) dengan analisis LLM via Ollama untuk menghasilkan prediksi pasar: 1X2, Asian Handicap, Over/Under, BTTS, dan EU Handicap.

## Stack

| Layer | Teknologi |
|-------|-----------|
| Backend | Python 3.12 + FastAPI |
| Database | SQLite + SQLAlchemy ORM |
| AI/LLM | Ollama (`qwen3.5:4b` default) |
| Scraping | Playwright Firefox + requests + BeautifulSoup |
| Frontend | Nuxt 3 + Vue 3 + Tailwind CSS (`frontend-v2s/`) |

## Fitur Utama

- **Multi-market prediction** — 1X2, Asian Handicap (quarter-ball), Over/Under, BTTS, EU Handicap
- **Ensemble model** — Negative Binomial (65%) + Poisson (35%) + Dixon-Coles correction
- **GAP model** — Generalised Attacking Performance (Wheatcroft 2020) untuk O/U dan BTTS
- **Venue split stats** — lambda home/away terpisah; prioritas: venue L5 → venue season → overall
- **Bad-form override gate** — override otomatis jika home team L5 ≤1 menang + lambda gap < 1.0
- **Value bet detection** — edge ≥7% vs implied probability pasar
- **Background predictions** — polling task ID, timeout 25 menit
- **Backtest** — re-run prediksi pada match selesai dengan 3 confidence bucket

## Instalasi

### Requirements

- Python 3.12+
- Node.js 18+
- Ollama (bisa di host lain, atur `OLLAMA_HOST`)
- Firefox (untuk Playwright)

### Backend

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
venv/bin/playwright install firefox
```

### Frontend

```bash
cd frontend-v2s
npm install
```

### Environment Variables

Buat file `.env` di root project:

```env
OLLAMA_HOST=http://localhost:11434   # atau IP Windows host jika Ollama di VM host
ODDS_API_KEY=                        # The Odds API (legacy, opsional)
RAPIDAPI_KEY=                        # RapidAPI / API-Football (legacy, opsional)
WHOSCORED_PROXY=                     # Opsional: http://[user:pass@]host:port atau socks5://host:port
TEAM_STATS_ARBITRATION_MODE=legacy   # legacy | shadow | canary | full
TEAM_STATS_ARBITRATION_CANARY_PERCENT=0
DOMESTIC_CUP_KILL_SWITCH=0            # 1 = semua arm cup fail-closed ke CONTROL
CONTEXT_BRIEF_MODE=off               # off (default) | shadow | on — brief berita pra-match
                                     # (Opsi A; dimatikan 2026-08-01 setelah fase ukur
                                     #  selesai & hasilnya negatif — lihat CLAUDE.md)
```

> **Catatan VM:** Jika backend jalan di Linux VM dan Ollama di Windows host, set `OLLAMA_HOST=http://192.168.0.162:11434` (bridged) atau `http://10.0.2.2:11434` (NAT). Windows harus set `OLLAMA_HOST=0.0.0.0:11434`.

`WHOSCORED_PROXY` dipakai oleh transport team stats, scraper match context, dan
discovery URL match WhoScored. Kosong berarti koneksi langsung. URL-encode karakter
khusus pada username/password (misalnya `@` menjadi `%40`); restart backend setelah
mengubah proxy agar sesi browser memakai konfigurasi baru. Skrip standalone perlu
mengekspor variabel ini ke environment shell.

## Menjalankan

```bash
# Backend
venv/bin/uvicorn backend.main:app --reload --port 8001

# Frontend (terminal terpisah)
cd frontend-v2s
npm run dev   # http://localhost:3000
```

## Struktur Project

```
footballTools/
├── backend/
│   ├── main.py                    # FastAPI entry point
│   ├── api/routes.py              # Semua API endpoints
│   ├── models/database.py         # SQLAlchemy ORM + init_db()
│   ├── core/
│   │   ├── config.py              # Ollama client, model default, system prompts
│   │   ├── math/
│   │   │   ├── poisson.py         # Poisson + Negative Binomial + Dixon-Coles
│   │   │   ├── ensemble.py        # Ensemble NB+Poisson+DC
│   │   │   └── gap.py             # GAP model (Wheatcroft 2020)
│   │   └── formatters/            # Prompt section builders (team, lineup, odds, h2h, ...)
│   ├── scraper/
│   │   ├── espn.py                # Fixtures + standings (primary source)
│   │   ├── understat.py           # xG, xGA, PPDA (Playwright)
│   │   ├── sofascore.py           # Lineups, H2H, match stats (Playwright)
│   │   ├── sofascore_odds.py      # Odds bet365 via Sofascore (Playwright)
│   │   ├── sofascore_team_stats.py# Season team stats dari Sofascore
│   │   ├── whoscored.py           # Player stats (Playwright)
│   │   ├── forebet.py             # Poisson probs Forebet (Playwright)
│   │   ├── fotmob.py              # Last lineup fallback (English lower leagues)
│   │   └── thestatsdontlie.py     # xG fallback untuk liga non-Understat
│   └── services/
│       ├── prediction_service.py  # Pipeline prediksi utama
│       ├── llm_service.py         # Ollama ReAct pipeline + single-shot fallback
│       ├── market_service.py      # Python-driven line + confidence selection
│       ├── form_calculator.py     # Form, record, streaks, clean sheet dari DB
│       └── odds_service.py        # Fetch + save odds + value bet detection
├── frontend-v2s/                  # Nuxt 3 frontend (aktif)
├── frontend/                      # React frontend (legacy)
├── gap_coefficients.json          # Koefisien GAP O/U (di-refit via API)
├── gap_btts_coefficients.json     # Koefisien GAP BTTS
├── backtest_25.py                 # Script backtest
├── bulk_scrape_odds.py            # Bulk scrape odds Sofascore
└── football.db                    # SQLite database
```

## Alur Prediksi

1. Scrape fixtures dari ESPN → simpan ke DB
2. Scrape xG stats dari Understat (atau thestatsdontlie.com sebagai fallback)
3. Scrape lineup dari Sofascore (~1 jam sebelum kickoff)
4. Scrape odds dari Sofascore/bet365 (butuh `sofascore_event_id` dari lineup)
5. Trigger prediksi via `POST /api/predict/{id}` → dapat `task_id`
6. Poll `GET /api/predict/task/{task_id}` hingga selesai

**Di dalam pipeline prediksi:**
- Python pre-compute ensemble matrix (NB + Poisson + Dixon-Coles) + GAP score
- LLM Turn 1 (ReAct): analisis singkat + arah pick (1X2, AH side)
- Python `_python_select_markets()`: pilih line optimal + kalkulasi edge + kalibrasi confidence
- Bad-form override gate: cek form L5 home team sebelum finalisasi pick
- Simpan prediksi ke DB + evaluasi akurasi jika match sudah selesai

## Arbitrasi Sumber Statistik Tim

WhoScored, Sofascore, dan provider xG disimpan sebagai snapshot canonical
append-only. Resolver memilih satu provider yang sama untuk home/away pada
setiap keluarga metrik; provider tidak dirata-ratakan. Snapshot harus tersedia
sebelum kickoff, memiliki identitas exact, unit canonical, scope, season, stage,
dan sample size yang valid.

Varian `naive_both` yang merata-ratakan provider hanya merupakan negative-control
diagnostik. Varian itu ditandai non-promotable, tidak dapat dipilih resolver, dan
tidak pernah mengubah prediksi produksi.

Mode runtime:

- `legacy`: pipeline lama tetap aktif; ini default.
- `shadow`: hasil resolver dan lima varian evaluasi dibekukan tanpa mengubah prediksi.
- `canary`: resolver dipakai hanya untuk persentase match yang stabil berdasarkan ID.
- `full`: resolver dipakai untuk scope liga yang eligible.

Domestic cup, continental club, dan national team tetap shadow-only. Readiness
report tidak pernah mengubah mode secara otomatis; promosi ke canary harus
dilakukan manual setelah seluruh gate bukti lolos.

## Domestic Cup Input Scope

Domestic cup menggunakan liga induk masing-masing tim untuk form, record,
venue form, clean sheet, AH/BTTS history, match statistics, dan standings.
Fallback dilakukan per sisi bila membership stale, ambigu, unresolved, atau
berbeda musim. `rest_days` dan H2H tetap lintas kompetisi.

`DOMESTIC_CUP_PARENT_INPUT_SCOPE_MODE=legacy` tersedia sebagai rollback; default
`active`. Normalisasi beda divisi tetap research-only dan tidak dapat mengubah
lambda, probability, market selection, atau Best Bet produksi.

```bash
# Coverage liga induk vs sampel cup (read-only)
venv/bin/python -m backend.tools.audit_domestic_cup_input_scope

# Migration ledger shadow append-only
venv/bin/python -m backend.tools.migrate_domestic_cup_strength_shadow --db football.db
venv/bin/python -m backend.tools.migrate_domestic_cup_strength_shadow --db football.db --apply

# Evaluasi historical/forward; penulisan artefak selalu eksplisit
venv/bin/python -m backend.tools.evaluate_domestic_cup_strength_shadow --mode historical
venv/bin/python -m backend.tools.evaluate_domestic_cup_strength_shadow --mode forward
venv/bin/python -m backend.tools.settle_domestic_cup_strength_shadow
```

Phase 3 memisahkan state pertandingan cup (single leg, leg pertama, posisi
agregat leg kedua, dan venue netral) dari context kekuatan divisi. Resolver
state hanya memasangkan leg melalui canonical team ID + kompetisi + musim +
round yang sama. Konflik provider dan agregat yang tidak terbukti menjadi
`UNKNOWN`/advisory; tidak ada fallback nama tim. Jalur ini masih shadow-only dan
tidak mengubah lambda, probabilitas, market, atau Best Bet produksi.

```bash
# Plan/apply schema append-only; apply memvalidasi backup dan menyimpan 2 terbaru
venv/bin/python -m backend.tools.migrate_domestic_cup_match_state --db football.db
venv/bin/python -m backend.tools.migrate_domestic_cup_match_state \
  --db football.db --apply --retain-backups 2

# Backfill metadata historis: dry-run default, tidak mengarang skor 90 menit
venv/bin/python -m backend.tools.backfill_domestic_cup_match_state --status finished
venv/bin/python -m backend.tools.backfill_domestic_cup_match_state \
  --status finished --apply

# Audit, settlement forward, dan evaluator research-only
venv/bin/python -m backend.tools.audit_domestic_cup_match_state
venv/bin/python -m backend.tools.settle_domestic_cup_match_state_shadow
venv/bin/python -m backend.tools.evaluate_domestic_cup_match_state_shadow --mode historical
venv/bin/python -m backend.tools.evaluate_domestic_cup_match_state_shadow --mode forward
```

Detail kontrak dan prosedur operasi tersedia di
[`docs/domestic_cup_match_state_shadow.md`](docs/domestic_cup_match_state_shadow.md).

Phase 4 menyatukan strength-gap dan match-state melalui satu policy dengan
ledger decision/result/evidence/rollout append-only. Deployment awal tetap
`SHADOW`; tidak ada auto-promotion dan authority yang hilang/drift selalu jatuh
ke `CONTROL`. Policy v2 hanya mengizinkan capture pre-kickoff `FORWARD_PIT`,
menghitung seluruh candidate dengan ensemble produksi yang sama, menandai
backtest historis sebagai `RECONSTRUCTED`, dan mengisolasi evidence/authority v1
dari gate rollout v2.

```bash
# Schema + seed authority SHADOW
venv/bin/python -m backend.tools.migrate_domestic_cup_policy --db football.db
venv/bin/python -m backend.tools.migrate_domestic_cup_policy \
  --db football.db --apply --retain-backups 2

# Evidence cycle: exit 2 adalah SHADOW_BLOCKED yang diharapkan saat sampel kurang
venv/bin/python -m backend.tools.run_domestic_cup_evidence_cycle --db football.db
venv/bin/python -m backend.tools.run_domestic_cup_evidence_cycle \
  --db football.db --apply
```

Runbook gate, canary maksimum 10%, promotion manual, demotion, dan emergency
kill switch tersedia di
[`docs/domestic_cup_policy_rollout.md`](docs/domestic_cup_policy_rollout.md).

Untuk UCL, UEL, dan UECL, Phase 4 memakai state provider-neutral sebagai satu-
satunya authority fase. League phase diperlakukan sebagai fixture tunggal,
final sebagai single-neutral, dan tie dua leg memakai `tie_id`/leg/round serta
aggregate pre-kickoff. Policy phase aktif hanya untuk evidence `FORWARD_PIT`
berstatus `READY` dengan artifact tervalidasi; state ambigu, reconstructed, atau
profile sparse turun ke generic UEFA tanpa inferensi kalender. Runbook artifact,
migration append-only, settlement, health, dan kill switch tersedia di
[`docs/uefa_phase_policy_rollout.md`](docs/uefa_phase_policy_rollout.md).

Backfill legacy sengaja memakai `coverage_end_at=NULL`, sehingga tidak pernah
lolos guard point-in-time. Snapshot tanpa canonical identity juga tetap
terisolasi dari resolver sampai mapping exact disetujui; hanya dual-write baru
dengan waktu observasi yang dapat menjadi evidence forward.

Lima varian evaluasi memakai engine
`source_only_pure_core_v2_no_legacy_league_reference`: sumber statistik diubah,
lalu lambda dan probabilitas dihitung ulang tanpa LLM, tanpa modifier
source-dependent dari prediksi final, dan tanpa league-average dari tabel legacy
yang sumbernya campuran. Adjustment liga baru boleh diaktifkan kembali setelah
tersedia reference distribution point-in-time dari provider yang sama. Report
dengan campuran policy version atau evaluation engine selalu berstatus `HOLD`.

```bash
# Periksa lalu terapkan schema immutable
venv/bin/python -m backend.tools.migrate_team_stat_snapshots --plan
venv/bin/python -m backend.tools.migrate_team_stat_snapshots --apply

# Periksa konflik legacy lalu backfill
venv/bin/python -m backend.tools.backfill_team_stat_snapshots \
  --output-json /tmp/team-stat-backfill-plan.json
venv/bin/python -m backend.tools.backfill_team_stat_snapshots \
  --apply --output-json /tmp/team-stat-backfill-applied.json

# Evaluasi frozen shadow records dan cek readiness
venv/bin/python -m backend.tools.replay_source_arbitration_ablation \
  --policy-version team_stats_source_policy_v2
venv/bin/python -m backend.tools.report_source_arbitration_readiness \
  --policy-version team_stats_source_policy_v2
```

## API Endpoints Utama

| Method | Endpoint | Deskripsi |
|--------|----------|-----------|
| `GET` | `/api/matches` | Daftar pertandingan |
| `GET` | `/api/matches/{id}` | Detail match + prediksi |
| `GET` | `/api/matches/{id}/domestic-cup-state` | State cup kanonis + shadow terbaru |
| `GET` | `/api/matches/{id}/domestic-cup-policy` | Frozen policy decision + evidence/authority |
| `GET` | `/api/domestic-cup/health` | Health ledger, evidence, rollout, dan kill switch |
| `GET` | `/api/matches/{id}/uefa-phase-policy` | Frozen UEFA phase-policy decision terbaru |
| `GET` | `/api/uefa/phase-policy/health` | Health artifact, ledger, settlement, dan kill switch UEFA |
| `POST` | `/api/predict/{id}` | Jalankan prediksi (background) |
| `GET` | `/api/predict/task/{task_id}` | Poll status prediksi |
| `POST` | `/api/scrape/espn/all` | Scrape fixtures semua liga |
| `POST` | `/api/scrape/xg?league=X` | Scrape xG satu liga |
| `POST` | `/api/scrape/sofascore/{id}` | Scrape lineup + H2H |
| `POST` | `/api/scrape/sofascore/stats-all/B` | Mulai job statistik tim Tier B |
| `GET` | `/api/scrape/jobs/{job_id}` | Poll progress job scrape |
| `POST` | `/api/scrape/odds/{id}` | Scrape odds |
| `GET` | `/api/standings/{league}` | Klasemen liga |
| `GET` | `/api/accuracy` | Statistik akurasi prediksi |
| `POST` | `/api/gap/fit` | Refit koefisien GAP O/U |
| `POST` | `/api/gap/fit/btts` | Refit koefisien GAP BTTS |

## Liga yang Didukung

**Top 5 + Liga Indonesia:**
Premier League, La Liga, Serie A, Bundesliga, Ligue 1, Liga 1, Liga 2

**Second divisions:**
Championship, League One, League Two, La Liga 2, Serie B, 2. Bundesliga, Ligue 2

**Cups:**
FA Cup, Carabao Cup, Champions League, Europa League, Conference League, Copa del Rey, Coppa Italia, DFB-Pokal, Coupe de France

## Model & Kalibrasi Confidence

| Kondisi | Confidence |
|---------|-----------|
| P ≥ 70% + edge ≥ 8pp | 0.76 |
| P ≥ 70% | 0.73 |
| P ≥ 62% + edge ≥ 6pp | 0.70 |
| P ≥ 60% | 0.67 |
| P ≥ 55% + edge ≥ 5pp | 0.65 |
| P ≥ 50% + edge ≥ 4pp | 0.62 |
| Lainnya | 0.55 |

## Script Utility

```bash
# Backtest pada match selesai
python -u backtest_25.py

# Bulk scrape odds Sofascore
venv/bin/python bulk_scrape_odds.py [--limit 100] [--delay 5] [--all]

# Refresh hasil match basi (tanggal lewat tapi masih `scheduled`) dari ESPN.
# Dry-run DEFAULT — tambahkan --apply untuk menulis. Tak pernah INSERT baris baru.
venv/bin/python -m backend.tools.refresh_stale_results
venv/bin/python -m backend.tools.refresh_stale_results --probe-upcoming   # tandai yang postponed
venv/bin/python -m backend.tools.refresh_stale_results --apply

# UEFA Phase-5: migration + bootstrap canary 10% (dry-run lalu apply)
venv/bin/python -m backend.tools.migrate_uefa_phase_policy --db football.db
venv/bin/python -m backend.tools.migrate_uefa_phase_policy --db football.db --apply

# Evidence/safety cycle dan perubahan authority (semuanya dry-run tanpa --apply)
venv/bin/python -m backend.tools.run_uefa_phase_evidence_cycle --db football.db
venv/bin/python -m backend.tools.manage_uefa_phase_rollout \
  --db football.db --target SHADOW --reason "operator investigation"
```

### Operasional evidence Asian Handicap dan Over/Under

AH hanya memakai quote pada line quarter-ball yang identik. Evidence forward
dibekukan sebagai satu entry executable pertama per pertandingan dan selector
arm; selector `exact_shadow` tidak mengubah pick produksi.

```bash
# Wajib dijalankan saat deployment baru: preflight tidak menulis apa pun.
venv/bin/python -m backend.tools.migrate_ah_forward_evidence_integrity

# Hanya bila preflight melaporkan planned (bukan duplicate): buat constraint DB.
venv/bin/python -m backend.tools.migrate_ah_forward_evidence_integrity --apply

# Recovery settlement bila cron pernah berhenti.
venv/bin/python -m backend.tools.settle_ah_forward_evaluations

# Report read-only untuk menilai arm exact-shadow; tidak melakukan cutover.
venv/bin/python -m backend.tools.evaluate_ah_forward_evidence --output-dir reports

# O/U memakai quote 1xBet pada arah dan line total yang tepat. Preflight lebih dulu,
# lalu --apply mengarantina evidence historis yang tidak memenuhi kontrak baru.
venv/bin/python -m backend.tools.migrate_ou_forward_evidence_integrity
venv/bin/python -m backend.tools.migrate_ou_forward_evidence_integrity --apply

# Recovery dan report read-only untuk cohort O/U yang eligible.
venv/bin/python -m backend.tools.settle_ou_forward_evaluations
venv/bin/python -m backend.tools.evaluate_ou_exact_line_performance --output-json reports/ou_forward_evidence.json
```

Jalankan closing capture melalui external cron. Kedua runner memakai lock yang
sama dan dijadwalkan selang-seling tiap menit, sehingga tidak overlap tetapi
masing-masing tetap mendapat cadence dua menit. Sesuaikan
`/path/to/footballTools` dengan lokasi deploy sebenarnya:

```cron
*/2 * * * * flock -n /tmp/football-forward-evidence.lock sh -lc 'cd /path/to/footballTools && venv/bin/python -m backend.tools.capture_ah_closing_odds --limit 100 >> logs/ah-forward-evidence-cron.log 2>&1'
1-59/2 * * * * flock -n /tmp/football-forward-evidence.lock sh -lc 'cd /path/to/footballTools && venv/bin/python -m backend.tools.capture_ou_closing_odds --limit 100 >> logs/ou-forward-evidence-cron.log 2>&1'
```

Cutover dilarang sampai arm `exact_shadow` memiliki 100 match unique dengan
entry exact executable dan settled, sekurangnya 70 close valid, serta report
tidak melaporkan duplicate valid match-arm.

> **Backup sebelum `--apply`.** `football.db` ber-`journal_mode=wal`, jadi `cp football.db`
> TIDAK menyalin `football.db-wal` dan salinannya kehilangan transaksi terakhir. Pakai:
> `sqlite3 football.db ".backup 'backups/football-$(date +%F-%H%M).db'"`

## Catatan Penting

- **ESPN ID di kolom `sofascore_id`** — legacy naming, jangan di-rename tanpa migrasi
- **Lineup dulu, baru odds** — `sofascore_event_id` dari lineup diperlukan untuk scrape odds
- **Ollama model default** — `qwen3.5:4b` (3.4GB, cukup untuk GPU 4GB VRAM); override via param `model`
- **Quarter-ball AH** — evaluasi hanya full win/lose; half win/half lose = `None` (tidak dievaluasi)
- **xG tidak tersedia** untuk English lower leagues, Liga 1/2 Indonesia, dan second divisions Eropa
