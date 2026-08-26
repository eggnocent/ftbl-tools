# Format UCL, UEL, dan UECL 2024/25–2026/27 untuk Pipeline Prediksi

Date: 2026-08-26

## Ruang lingkup dan otoritas

Catatan ini merangkum format UEFA Champions League (UCL), UEFA Europa League
(UEL), dan UEFA Conference League (UECL) untuk ruleset yang didukung sistem:
**2024/25, 2025/26, dan 2026/27**. Fokusnya adalah metadata dan state yang
dibutuhkan pipeline pertandingan/prediksi. Uraian detail memakai regulasi resmi
UEFA edisi **2026/27**, yang pada halaman terbaru memiliki enforcement date 29
Juli 2026, lalu mencatat delta ruleset yang relevan untuk dua musim sebelumnya.

Kalender berasal dari lowdown resmi UEFA yang diperbarui 25 Agustus 2026. UEFA
menyatakan tanggal dapat berubah; karena itu kalender harus dianggap data
berversi/dapat diperbarui, bukan konstanta format permanen.

## Matriks ruleset yang didukung

Struktur league phase baru berlaku mulai 2024/25: 36 klub, delapan pertandingan
per klub untuk UCL/UEL dan enam untuk UECL, kemudian knockout phase play-offs
bagi peringkat 9–24. Struktur stage, pembedaan dua jenis play-offs, final netral,
dan penghapusan away-goals rule sama pada ketiga ruleset yang didukung.

| Ruleset | KPO/R16 host leg kedua | Quarter-final host leg kedua | Semi-final host leg kedua |
|---|---|---|---|
| 2024/25 | Seeded club | Ditentukan draw | Ditentukan draw |
| 2025/26 | Seeded club | Rank 1–4, diwariskan melalui bracket | Rank 1–2, diwariskan melalui bracket |
| 2026/27 | Seeded club | Rank 1–4, diwariskan melalui bracket | Rank 1–2, diwariskan melalui bracket |

Delta ini harus menjadi aturan season-specific, bukan hasil inference dari
identitas klub yang masih hidup. Rujukan resmi: [draw knockout
2024/25](https://www.uefa.com/uefachampionsleague/news/0296-1d0c26a3003a-1f9eb25a0553-1000--uefa-champions-league-round-of-16-quarter-final-and-semi/)
dan [format 2025/26](https://www.uefa.com/uefachampionsleague/news/0296-1d21e9bdf7e4-808a7511165c-1000--2025-26-champions-league-teams-format-dates-draws-final/).
Ruleset di luar tiga musim ini sengaja fail closed sampai regulasi musim tersebut
diverifikasi dan ditambahkan.

## Ringkasan perbedaan

| Elemen | UCL | UEL | UECL |
|---|---|---|---|
| Klub di league phase | 36 | 36 | 36 |
| Komposisi peserta 2026/27 | 29 direct + 7 pemenang play-off | 12 direct domestik + 1 slot pemegang UECL + 12 pemenang play-off + 11 transfer UCL | Semua 36 melalui qualifying, termasuk jalur transfer dari UEL; tidak ada direct berth |
| Laga league phase per klub | 8: 4 home, 4 away | 8: 4 home, 4 away | 6: 3 home, 3 away |
| Pot league phase | 4 × 9 | 4 × 9 | 6 × 6 |
| Lawan per pot | 2: 1 home, 1 away | 2: 1 home, 1 away | 1; pot dipasangkan 1/2, 3/4, 5/6 untuk alokasi 1 home + 1 away per pasangan |
| Jalur qualifying | Champions path Q1–Q3; League path Q2–Q3 | Main path Q1–Q3; Champions path Q3 | Main path Q1–Q3; Champions path Q2–Q3 |
| Format setelah league phase | Sama untuk ketiganya | Sama untuk ketiganya | Sama untuk ketiganya |

Komposisi peserta di atas mengikuti lowdown resmi [UCL](https://www.uefa.com/uefachampionsleague/news/02a6-20d57cfcd03e-407c22a7f465-1000--2026-27-champions-league-teams-dates-draws-format-final/),
[UEL](https://www.uefa.com/uefaeuropaleague/news/02a6-20d57d095740-e1e0b3de85df-1000--2026-27-europa-league-teams-dates-draws-format-final/),
dan [UECL](https://www.uefa.com/uefaconferenceleague/news/02a6-20d57d15f093-a90cf54c928f-1000--2026-27-conference-league-teams-dates-draws-format-final/).
UEFA juga merangkum line-up draw aktual sebagai 29+7 untuk UCL; 13 automatic,
12 pemenang play-off, dan 11 transfer UCL untuk UEL; serta 24 pemenang play-off
dan 12 tim kalah dari play-off UEL untuk UECL dalam [lowdown draw ketiga
kompetisi](https://www.uefa.com/uefachampionsleague/news/02a8-216eb10b789e-0768c05cf31b-1000--champions-league-europa-league-and-conference-league-leag/).

## Nomenklatur stage dan round kanonis

Nama berikut harus dipertahankan sebagai stage/round berbeda; khususnya, jangan
menyamakan play-off sebelum league phase dengan play-off setelah league phase.

### UCL

- `FIRST_QUALIFYING_ROUND` — champions path
- `SECOND_QUALIFYING_ROUND` — champions path atau league path
- `THIRD_QUALIFYING_ROUND` — champions path atau league path
- `QUALIFYING_PLAY_OFFS` — champions path atau league path
- `LEAGUE_PHASE`
- `KNOCKOUT_PHASE_PLAY_OFFS`
- `ROUND_OF_16`
- `QUARTER_FINALS`
- `SEMI_FINALS`
- `FINAL`

### UEL

- `FIRST_QUALIFYING_ROUND` — main path
- `SECOND_QUALIFYING_ROUND` — main path
- `THIRD_QUALIFYING_ROUND` — main path atau champions path
- `QUALIFYING_PLAY_OFFS`
- lalu stage utama yang sama dengan UCL

### UECL

- `FIRST_QUALIFYING_ROUND` — main path
- `SECOND_QUALIFYING_ROUND` — main path atau champions path
- `THIRD_QUALIFYING_ROUND` — main path atau champions path
- `QUALIFYING_PLAY_OFFS` — main path atau champions path
- lalu stage utama yang sama dengan UCL

Dasarnya adalah daftar stage resmi dalam [UCL Article
13](https://documents.uefa.com/r/Regulations-of-the-UEFA-Champions-League-2026/27/Article-13-Competition-stages-Online),
[UEL Article 13](https://documents.uefa.com/r/Regulations-of-the-UEFA-Europa-League-2026/27/Article-13-Competition-stages-Online),
dan [UECL Article 13](https://documents.uefa.com/r/Regulations-of-the-UEFA-Conference-League-2026/27/Article-13-Competition-stages-Online).

## Qualifying dan play-offs sebelum league phase

Ketiga kompetisi memakai tie dua leg, satu laga home dan satu away. Pemenang
ditentukan dari aggregate goals; UEFA dapat secara luar biasa menetapkan tie
satu leg bila keadaan mengharuskannya. Draw menentukan pasangan dan siapa yang
menjadi tuan rumah leg pertama. Seeding qualifying memakai club coefficient di
awal musim.

Rujukan format tie: [UCL Article
15](https://documents.uefa.com/r/Regulations-of-the-UEFA-Champions-League-2026/27/Article-15-Match-system-qualifying-phase-and-play-offs-Online),
[UEL Article 15](https://documents.uefa.com/r/Regulations-of-the-UEFA-Europa-League-2026/27/Article-15-Match-system-qualifying-phase-and-play-offs-Online),
dan [UECL Article 15](https://documents.uefa.com/r/Regulations-of-the-UEFA-Conference-League-2026/27/Article-15-Match-system-qualifying-phase-and-play-offs-Online).
Rujukan draw: [UCL Article
14](https://documents.uefa.com/r/Regulations-of-the-UEFA-Champions-League-2026/27/Article-14-Draw-system-qualifying-phase-and-play-offs-Online),
[UEL Article 14](https://documents.uefa.com/r/Regulations-of-the-UEFA-Europa-League-2026/27/Article-14-Draw-system-qualifying-phase-and-play-offs-Online),
dan [UECL Article 14](https://documents.uefa.com/r/Regulations-of-the-UEFA-Conference-League-2026/27/Article-14-Draw-system-qualifying-phase-and-play-offs-Online).

UEL dan UECL Article 14 secara eksplisit melarang pasangan dari asosiasi yang
sama pada qualifying. Teks UCL Article 14 edisi terbaru tidak memuat kalimat
tersebut, sehingga pipeline tidak boleh menggeneralisasi constraint UEL/UECL ke
UCL tanpa menyimpan season-specific draw procedure/constraint UEFA.

Transfer antar-kompetisi hanya terjadi selama qualifying/pre-league. Setelah
league phase dimulai, posisi 25–36 gugur dari Eropa dan tidak berpindah ke
kompetisi UEFA di bawahnya.

## League phase

Ketiganya memakai satu tabel berisi 36 klub, bukan delapan grup. Setiap pairing
merupakan single match. UCL dan UEL memberi setiap klub delapan lawan berbeda,
empat home dan empat away. UECL memberi enam lawan berbeda, tiga home dan tiga
away. Kemenangan/seri/kalah bernilai 3/1/0.

Secara prinsip, klub tidak memainkan lebih dari dua laga home atau dua laga
away berturut-turut. Dalam dua matchday pertama dan dua matchday terakhir,
setiap klub dijadwalkan masing-masing satu laga home dan satu away, meskipun UEFA
dapat melakukan derogasi.

Alokasi draw:

- UCL: empat pot berisi sembilan klub; titleholder UCL menjadi top seed pot 1.
  Setiap klub mendapat dua lawan dari tiap pot, satu home dan satu away.
- UEL: empat pot berisi sembilan klub, dengan pola dua lawan per pot yang sama.
- UECL: enam pot berisi enam klub; satu lawan dari tiap pot. Untuk menentukan
  home/away, pot dipasangkan 1/2, 3/4, dan 5/6, dengan satu laga home dan satu
  laga away dari setiap pasangan pot.

Pada ketiganya, secara prinsip tidak ada lawan dari asosiasi sendiri dan satu
klub menghadapi maksimum dua klub dari satu asosiasi asing. UEFA dapat
menyesuaikan kondisi untuk mencegah deadlock atau memenuhi constraint lain.

Sumber draw: [UCL Article
16](https://documents.uefa.com/r/Regulations-of-the-UEFA-Champions-League-2026/27/Article-16-Draw-system-league-phase-Online),
[UEL Article 16](https://documents.uefa.com/r/Regulations-of-the-UEFA-Europa-League-2026/27/Article-16-Draw-system-league-phase-Online),
dan [UECL Article 16](https://documents.uefa.com/r/Regulations-of-the-UEFA-Conference-League-2026/27/Article-16-Draw-system-league-phase-Online).
Sumber match system: [UCL Article
17](https://documents.uefa.com/r/Regulations-of-the-UEFA-Champions-League-2026/27/Article-17-Match-system-league-phase-Online),
[UEL Article 17](https://documents.uefa.com/r/Regulations-of-the-UEFA-Europa-League-2026/27/Article-17-Match-system-league-phase-Online),
dan [UECL Article 17](https://documents.uefa.com/r/Regulations-of-the-UEFA-Conference-League-2026/27/Article-17-Match-system-league-phase-Online).

Ada pula constraint khusus draw 2026/27: fixture dengan pasangan dan home team
yang sama tidak boleh berulang selama tiga musim berturut-turut. UEFA telah
mengumumkan constraint ini untuk [UCL](https://www.uefa.com/uefachampionsleague/news/029a-1de997bb1779-486bab913658-1000--uefa-champions-league-league-phase-draw/),
[UEL](https://editorial.uefa.com/resources/029c-1e97e3424ec9-3b08f83fd9c6-1000/uel_league_phase_draw_procedure.pdf),
dan [UECL](https://editorial.uefa.com/resources/029c-1e97e465f313-a2b58db2ada2-1000/uecl_league_phase_draw_procedure.pdf).
Ini adalah draw constraint, bukan fitur kekuatan atau hasil pertandingan.

## Ranking dan tiebreak

Urutan tiebreak league phase identik untuk ketiga kompetisi:

1. Goal difference league phase.
2. Goals scored league phase.
3. Away goals scored league phase.
4. Wins league phase.
5. Away wins league phase.
6. Jumlah kolektif poin semua lawan league phase.
7. Goal difference kolektif semua lawan league phase.
8. Goals scored kolektif semua lawan league phase.
9. Disciplinary points yang lebih rendah: red card 3, yellow card 1, dan
   dismissal karena dua yellow dalam satu laga 3.
10. Club coefficient yang lebih tinggi.

Sumber: [UCL Article
18](https://documents.uefa.com/r/Regulations-of-the-UEFA-Champions-League-2026/27/Article-18-Equality-of-points-league-phase-Online),
[UEL Article 18](https://documents.uefa.com/r/Regulations-of-the-UEFA-Europa-League-2026/27/Article-18-Equality-of-points-league-phase-Online),
dan [UECL Article 18](https://documents.uefa.com/r/Regulations-of-the-UEFA-Conference-League-2026/27/Article-18-Equality-of-points-league-phase-Online).

Outcome tabel juga identik:

- Rank 1–8 langsung ke round of 16.
- Rank 9–24 masuk knockout phase play-offs.
- Rank 25–36 gugur dan tidak ditransfer ke kompetisi lain.

## Knockout bracket dan venue leg kedua

Aturan 2026/27 identik untuk UCL, UEL, dan UECL:

- Knockout phase play-offs membuat seeded pairs 9/10, 11/12, 13/14, 15/16
  dan unseeded pairs 17/18, 19/20, 21/22, 23/24.
- Channel pasangan adalah 9/10 melawan 23/24; 11/12 melawan 21/22; 13/14
  melawan 19/20; dan 15/16 melawan 17/18.
- Seeded club pada prinsipnya menjadi host leg kedua.
- Di round of 16, top eight dipasangkan sebagai 1/2, 3/4, 5/6, 7/8 dan masuk
  ke slot bracket yang terkait dengan pemenang knockout phase play-off. Klub
  top-eight pada prinsipnya menjadi host leg kedua.
- Quarter-final dan semi-final mengikuti bracket yang sudah ditentukan. Rank
  1–4 memiliki privilege host leg kedua di quarter-final; rank 1–2 juga di
  semi-final.
- Jika seeded club gugur, klub yang menyingkirkannya mewarisi posisi seeding
  pada jalur bracket. Seeding tidak dihitung ulang setiap ronde.
- Di final, sisi silver bracket adalah nominal home hanya untuk administrasi.

Sumber: [UCL Article
19](https://documents.uefa.com/r/Regulations-of-the-UEFA-Champions-League-2026/27/Article-19-Draw-system-knockout-phase-Online),
[UEL Article 19](https://documents.uefa.com/r/Regulations-of-the-UEFA-Europa-League-2026/27/Article-19-Draw-system-knockout-phase-Online),
dan [UECL Article 19](https://documents.uefa.com/r/Regulations-of-the-UEFA-Conference-League-2026/27/Article-19-Draw-system-knockout-phase-Online).

Article 19 tidak menetapkan larangan same-association atau rematch dalam
knockout bracket. Constraint league-phase tidak boleh dibawa ke knockout secara
otomatis.

## Dua leg, extra time, penalti, dan away goals

Semua knockout match selain final adalah dua leg home/away, kecuali UEFA
menetapkan one-leg tie karena keadaan khusus. Tim dengan aggregate goals lebih
besar lolos. Jika aggregate sama setelah leg kedua, langsung dimainkan dua
periode extra time masing-masing 15 menit pada akhir leg kedua, kemudian
penalty shoot-out jika tetap imbang.

Konsekuensinya, **away-goals rule tidak berlaku**. Ini merupakan inferensi
langsung dari regulasi: aggregate yang sama tanpa syarat jumlah gol tandang
selalu menuju extra time. Field `away_goals_scored` pada league table hanya
tiebreak ranking dan sama sekali bukan aturan penentu tie.

Sumber knockout system: [UCL Article
20](https://documents.uefa.com/r/Regulations-of-the-UEFA-Champions-League-2026/27/Article-20-Match-system-knockout-phase-Online),
[UEL Article 20](https://documents.uefa.com/r/Regulations-of-the-UEFA-Europa-League-2026/27/Article-20-Match-system-knockout-phase-Online),
dan [UECL Article 20](https://documents.uefa.com/r/Regulations-of-the-UEFA-Conference-League-2026/27/Article-20-Match-system-knockout-phase-Online).
Sumber extra time/penalti: [UCL Article
21](https://documents.uefa.com/r/Regulations-of-the-UEFA-Champions-League-2026/27/Article-21-Knockout-system-extra-time-and-penalty-shoot-outs-Online),
[UEL Article 21](https://documents.uefa.com/r/Regulations-of-the-UEFA-Europa-League-2026/27/Article-21-Knockout-system-extra-time-and-penalty-shoot-outs-Online),
dan [UECL Article 21](https://documents.uefa.com/r/Regulations-of-the-UEFA-Conference-League-2026/27/Article-21-Knockout-system-extra-time-and-penalty-shoot-outs-Online).

Final adalah satu pertandingan pada stadion netral yang telah ditentukan. Bila
imbang setelah 90 menit: 2 × 15 menit extra time, lalu penalti. Lihat [UCL
Article 22](https://documents.uefa.com/r/Regulations-of-the-UEFA-Champions-League-2026/27/Article-22-Match-system-final-Online),
[UEL Article 22](https://documents.uefa.com/r/Regulations-of-the-UEFA-Europa-League-2026/27/Article-22-Match-system-final-Online),
dan [UECL Article 22](https://documents.uefa.com/r/Regulations-of-the-UEFA-Conference-League-2026/27/Article-22-Match-system-final-Online).

## Kalender dan venue final 2026/27

### UCL

- Q1: 7/8 dan 14/15 Juli 2026
- Q2: 21/22 dan 28/29 Juli
- Q3: 4/5 dan 11 Agustus
- Qualifying play-offs: 18/19 dan 25/26 Agustus
- League phase MD1–8: 8–10 Sep; 13/14 Okt; 20/21 Okt; 3/4 Nov; 24/25 Nov;
  8/9 Des; 19/20 Jan; 27 Jan
- Knockout phase play-offs: 16/17 dan 23/24 Februari 2027
- Round of 16: 9/10 dan 16/17 Maret
- Quarter-finals: 6/7 dan 13/14 April
- Semi-finals: 27/28 April dan 4/5 Mei
- Final: 5 Juni 2027, Estadio Metropolitano, Madrid

### UEL

- Q1: 9 dan 16 Juli 2026
- Q2: 23 dan 30 Juli
- Q3: 6 dan 13 Agustus
- Qualifying play-offs: 20 dan 27 Agustus
- League phase MD1–8: 16/17 Sep; 15 Okt; 22 Okt; 5 Nov; 26 Nov; 10 Des;
  21 Jan; 28 Jan
- Knockout phase play-offs: 18 dan 25 Februari 2027
- Round of 16: 11 dan 18 Maret
- Quarter-finals: 8 dan 15 April
- Semi-finals: 29 April dan 6 Mei
- Final: 26 Mei 2027, Stadion Frankfurt, Frankfurt

### UECL

- Q1: 9 dan 16 Juli 2026
- Q2: 23 dan 30 Juli
- Q3: 6 dan 13 Agustus
- Qualifying play-offs: 20 dan 27 Agustus
- League phase MD1–6: 15 Okt; 22 Okt; 5 Nov; 26 Nov; 10 Des; 17 Des
- Knockout phase play-offs: 18 dan 25 Februari 2027
- Round of 16: 11 dan 18 Maret
- Quarter-finals: 8 dan 15 April
- Semi-finals: 29 April dan 6 Mei
- Final: 2 Juni 2027, Beşiktaş Park, Istanbul

Sumber kalender/venue adalah lowdown resmi [UCL](https://www.uefa.com/uefachampionsleague/news/02a6-20d57cfcd03e-407c22a7f465-1000--2026-27-champions-league-teams-dates-draws-format-final/),
[UEL](https://www.uefa.com/uefaeuropaleague/news/02a6-20d57d095740-e1e0b3de85df-1000--2026-27-europa-league-teams-dates-draws-format-final/),
dan [UECL](https://www.uefa.com/uefaconferenceleague/news/02a6-20d57d15f093-a90cf54c928f-1000--2026-27-conference-league-teams-dates-draws-format-final/).
Jangan memakai tanggal tersebut sebagai satu-satunya classifier round karena
jadwal dapat berubah atau laga dapat dipindah.

## Metadata minimal per match

Metadata berikut cukup untuk mencegah sebagian besar kekeliruan format dan
memberi model konteks pertandingan yang benar:

| Field | Kegunaan |
|---|---|
| `competition_code` | `UCL`, `UEL`, atau `UECL`; jangan hanya mengandalkan display name |
| `season` / `ruleset_version` | Mengikat keputusan format ke regulasi musim yang benar |
| `stage_code` | Memisahkan qualifying, league phase, knockout, dan final |
| `round_code` / `round_name` | Terutama membedakan `QUALIFYING_PLAY_OFFS` dari `KNOCKOUT_PHASE_PLAY_OFFS` |
| `qualifying_path` | `CHAMPIONS`, `LEAGUE`, `MAIN`, atau null |
| `matchday` | 1–8 untuk UCL/UEL; 1–6 untuk UECL; null di knockout |
| `tie_id` | Menghubungkan dua leg secara provider-neutral |
| `tie_format` | `LEAGUE_SINGLE_MATCH`, `TWO_LEG`, `SINGLE_LEG_EXCEPTION`, atau `SINGLE_LEG_FINAL` |
| `leg_number` | 1, 2, atau null untuk league phase/final |
| `scheduled_home_team_id` / `scheduled_away_team_id` | Orientasi fixture aktual |
| `venue_mode` | `HOME`, `NEUTRAL`, atau exceptional venue state |
| `nominal_home_only` | True untuk final; mencegah model memberi home advantage dari label administratif |
| `first_leg_home_team_id` | Audit orientasi tie dan aggregate |
| `aggregate_home_goals` / `aggregate_away_goals` | State pre-match leg kedua dalam orientasi tie yang konsisten |
| `away_goals_rule` | Selalu false untuk ruleset ini; jangan derivasi dari ranking tiebreak |
| `extra_time_possible` / `penalties_possible` | True untuk decisive second leg dan final, bukan leg pertama/league match biasa |
| `league_rank_at_draw` | Menentukan channel bracket dan seeding awal |
| `bracket_seed_rank` | Harus diwariskan oleh tim yang menyingkirkan seed; menentukan privilege leg kedua |
| `seeded_for_tie` | Menjelaskan alokasi host leg kedua |
| `bracket_slot` | Menjaga jalur predetermined setelah draw |
| `provider_round_raw` | Audit mapping provider ke canonical round |
| `observed_at` / `evidence_mode` | Menjaga PIT/as-of; metadata yang baru diketahui belakangan tidak boleh dianggap prematch |

Untuk league standings yang dihitung internal, diperlukan pula points, GD,
goals, away goals, wins, away wins, daftar lawan dan agregat performa lawan,
disciplinary points, serta club coefficient agar seluruh urutan tiebreak dapat
direproduksi.

## Implikasi untuk model/pipeline

1. Registry format harus diindeks oleh `competition + season + stage`, bukan
   hanya nama kompetisi. Satu kompetisi berisi single league matches, two-leg
   ties, kemungkinan one-leg exception, dan single neutral final.
2. `QUALIFYING_PLAY_OFFS` dan `KNOCKOUT_PHASE_PLAY_OFFS` wajib menjadi dua enum
   berbeda. String provider "Play-offs" tanpa stage tidak cukup untuk inference.
3. League-phase home/away adalah home advantage normal, tetapi final harus
   netral walaupun feed memberi salah satu tim label home.
4. Leg kedua harus membawa aggregate state, extra-time/penalty eligibility,
   original league rank, dan inherited bracket seed. Menghitung seed ulang dari
   identitas tim saat ini akan salah.
5. `away_goals_rule=false` dan `away_goals_scored` untuk tiebreak tabel adalah
   dua konsep berbeda.
6. Posisi 25–36 setelah league phase berarti `ELIMINATED`, bukan `TRANSFERRED`.
   Competition feeding hanya relevan di qualifying/pre-league.
7. Draw constraints harus disimpan terpisah dari predictive strength features.
   Constraint dapat berubah berdasarkan keputusan UEFA dan tidak seharusnya
   mengubah lambda pertandingan.
8. Kalender harus menjadi data season-specific yang dapat di-refresh. Stage
   tidak boleh ditentukan hanya dari rentang tanggal.
9. Semua metadata format perlu `observed_at` dan provenance agar replay/backtest
   tidak memakai hasil draw, ranking akhir, atau bracket state yang belum
   tersedia pada waktu prediksi.

## Kesimpulan

Format ketiganya hampir identik dari ranking league phase hingga final. Perbedaan
utama adalah jumlah laga/pot UECL serta jalur masuk qualifying. Risiko terbesar
bagi sistem bukan formula hasil, melainkan metadata: nama play-off ambigu,
orientasi aggregate, final nominal-home, dan seeding bracket yang diwariskan.
Sebelum menambah adjustment prediksi khusus UCL/UEL/UECL, pipeline sebaiknya
terlebih dahulu memiliki state model tersebut secara season-aware dan PIT-safe.
