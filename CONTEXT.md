# Football Match Intelligence

Istilah kanonis untuk menggambarkan identitas kompetisi dan state pertandingan yang dipakai sepanjang ingestion, audit, dan prediction.

## Competition format

**Competition Code**:
Identitas kanonis kompetisi UEFA: `UCL`, `UEL`, atau `UECL`.
_Avoid_: nama tampilan provider sebagai identitas

**Season Key**:
Musim lintas tahun dalam bentuk penuh `YYYY-YYYY`, misalnya `2026-2027`.
_Avoid_: `26/27`, tahun akhir saja

**Stage**:
Bagian besar kompetisi: `QUALIFYING`, `LEAGUE_PHASE`, atau `KNOCKOUT_PHASE`.
_Avoid_: phase sebagai sinonim round

**Round**:
Tahap pertandingan spesifik di dalam sebuah Stage, seperti `QUALIFYING_PLAY_OFFS`, `KNOCKOUT_PHASE_PLAY_OFFS`, atau `ROUND_OF_16`.
_Avoid_: `PLAY_OFFS` tanpa kualifikasi

**Qualifying Play-offs**:
Round dua leg terakhir sebelum League Phase.
_Avoid_: play-offs, knockout play-offs

**Knockout Phase Play-offs**:
Round dua leg setelah League Phase antara peringkat 9–24.
_Avoid_: play-offs, qualifying play-offs

**League Phase Fixture**:
Satu pertandingan mandiri dalam tabel liga 36 klub; bukan leg dari sebuah tie.
_Avoid_: group-stage leg, knockout leg

**Tie**:
Pasangan dua klub dalam satu competition, season, stage, dan round yang secara aturan diselesaikan melalui dua leg.
_Avoid_: dua laga yang hanya berdekatan tanggalnya

**Leg**:
Urutan pertandingan pertama atau kedua di dalam sebuah Tie.
_Avoid_: fixture number

**Single-leg Exception**:
Tie qualifying atau knockout yang secara eksplisit ditetapkan UEFA menjadi satu pertandingan karena keadaan khusus.
_Avoid_: single fixture biasa

**Final**:
Pertandingan tunggal di venue netral; home team hanya nominal untuk administrasi.
_Avoid_: one-leg knockout home fixture

## Evidence and state

**Competition Observation**:
Bukti provider yang immutable tentang competition, season, stage, round, format, venue, leg, atau hasil sebuah pertandingan pada waktu tertentu.
_Avoid_: current metadata row

**Forward PIT Evidence**:
Competition Observation yang benar-benar tersedia pada waktu observasinya dalam operasi berjalan.
_Avoid_: historical backfill

**Reconstructed Evidence**:
Competition Observation historis yang dibangun setelah kejadian dan hanya layak untuk audit.
_Avoid_: point-in-time evidence

**Competition Match State**:
Interpretasi kanonis read-only dari seluruh Competition Observation yang tersedia sampai batas as-of.
_Avoid_: provider payload

**Prediction Eligible**:
State yang lengkap, tidak konflik, dan seluruh field penentunya berasal dari Forward PIT Evidence.
_Avoid_: structurally resolved
