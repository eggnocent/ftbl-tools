# Generate 6 September 2026 WIB

50 pertandingan, 49 prapertandingan. Data skor dari database lokal.

Hasil per market memakai prediksi terakhir yang masih tersimpan. Match 46500 analysis-only setelah kickoff dikeluarkan dari ringkasan prapertandingan.

W=menang penuh; HW=menang separuh; P=refund; HL=kalah separuh; L=kalah penuh. Rate=(W+HW)/(W+HW+HL+L). Gate tidak mengubah benar/salah prediksi; subset tanpa gate ditampilkan terpisah.

| Market | N prematch | W | HW | P | HL | L | Rate | Tanpa gate (W/HW/P/HL/L) |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| 1X2 | 49 | 26 | 0 | 0 | 0 | 23 | 53.1% | 26/0/0/0/23 |
| Asian Handicap | 49 | 15 | 7 | 0 | 4 | 23 | 44.9% | 9/0/0/3/9 |
| Over/Under | 49 | 32 | 0 | 0 | 0 | 17 | 65.3% | 11/0/0/0/14 |
| BTTS | 49 | 23 | 0 | 0 | 0 | 26 | 46.9% | 17/0/0/0/14 |
| EU Handicap | 49 | 35 | 0 | 0 | 0 | 14 | 71.4% | 22/0/0/0/12 |
| Double Chance | 49 | 38 | 0 | 0 | 0 | 11 | 77.6% | 38/0/0/0/11 |

## Best Bet per policy

Policy tidak dijumlahkan karena dua pertandingan MLS digenerate beberapa kali. ROI memakai entry odds tersimpan dan stake 1 unit per pick; bukan EV model.

- aggressive_net_ev_v1: 2/2 picks; {'win': 1, 'loss': 1}; profit 0.5390000000000001; ROI 0.2695000000000001
- aggressive_net_ev_v2: 2/2 picks; {'win': 1, 'loss': 1}; profit 0.5390000000000001; ROI 0.2695000000000001
- displayed_markets_net_ev_v3: 31/48 picks; {'loss': 16, 'win': 15}; profit 2.6949999999999994; ROI 0.08693548387096772

## Best Bet aturan enam kartu (v3)

| Market | Picks | W | L | Profit unit | ROI |
|---|---:|---:|---:|---:|---:|
| 1X2 | 20 | 10 | 10 | +4.817 | +24.1% |
| Over/Under | 8 | 4 | 4 | -0.832 | -10.4% |
| BTTS | 3 | 1 | 2 | -1.290 | -43.0% |

Konflik dengan kartu market: 0.

Angka keuntungan adalah settlement teoritis pada odds entry tercatat, bukan transaksi taruhan yang diverifikasi. ROI EU/market umum perlu kehati-hatian: tersedianya angka entry tidak membuktikan semua provenance kontrak; EU tetap dikecualikan dari selector baru karena quote belum terverifikasi. Sampel satu hari tidak membuktikan performa berkelanjutan.

## Detail semua pertandingan

| ID | Pertandingan | Skor | 1X2 | AH | OU | BTTS | EU | DC | Best Bet (observasi pertama) |
|---|---|---|---|---|---|---|---|---|---|
| 46499 | Portland Timbers vs Minnesota United FC | 5-4 | Home W | Away +0.25 L [gate] | Over 2.5 W [gate] | Yes W | Home +1 W | 1X W | 1x2 Home @ 2.539 W |
| 46500 | Vancouver Whitecaps vs St. Louis CITY SC | 1-3 | Home L [post] | Home -0.25 L [gate] [post] | Over 2.5 W [gate] [post] | No L [gate] [post] | Home -1 L [gate] [post] | 1X L [post] | btts No @ 2.347 L |
| 47099 | Fagiano Okayama vs Sanfrecce Hiroshima | 3-2 | Away L | Away -0.25 L | Over 2.5 W | Yes W [gate] | Away +1 L [gate] | X2 L | 1x2 Away @ 2.007 L |
| 47100 | JEF United Ichihara-Chiba vs Gamba Osaka | 2-0 | Away L | Away -0.25 L | Over 2.5 L | Yes L | Away +1 L | X2 L | over_under Over 2.5 @ 1.765 L |
| 47101 | Kashima Antlers vs Urawa Red Diamonds | 0-1 | Home L | Away +0.75 W | Under 3.5 W [gate] | Yes L | Away +1 W | 1X L | btts Yes @ 1.65 L |
| 47102 | Nagoya Grampus vs Machida Zelvia | 1-3 | Away W | Home +0.25 L [gate] | Over 2.5 W | Yes W | Away +1 W [gate] | X2 W | over_under Over 2.5 @ 1.846 W |
| 47106 | Vissel Kobe vs V-Varen Nagasaki | 3-1 | Home W | Home -0.25 W | Under 3.5 L [gate] | Yes W [gate] | Home -1 W | 1X W | 1x2 Home @ 1.698 W |
| 47105 | Kawasaki Frontale vs Shimizu S-Pulse | 3-1 | Home W | Away +0.25 L [gate] | Over 2.5 W [gate] | No L [gate] | Away +1 L | 1X W | NO_BET / no ledger |
| 47104 | Kashiwa Reysol vs Yokohama F. Marinos | 0-2 | Home L | Away +0.25 W [gate] | Over 2.5 L | Yes L [gate] | Away +1 W | 1X L | over_under Over 2.5 @ 1.783 L |
| 47103 | Cerezo Osaka vs Tokyo Verdy 1969 | 0-0 | Home L | Home -0.25 HL | Under 3.5 W [gate] | Yes L [gate] | Home +1 W [gate] | 1X W | 1x2 Home @ 1.811 L |
| 48386 | Gimcheon Sangmu FC vs Gwangju FC | 2-2 | Home L | Away +0.25 HW [gate] | Under 2.5 L | No L | Away +1 W | 1X W | over_under Under 2.5 @ 2.05 L |
| 48387 | FC Anyang vs Gangwon FC | 0-3 | Away W | Home +0.25 L [gate] | Under 3.5 W [gate] | Yes L [gate] | Home +1 L | X2 W | NO_BET / no ledger |
| 46157 | FC Groningen vs FC Twente | 2-2 | Away L | Home +0.75 W [gate] | Over 2.5 W | Yes W | Away +1 W [gate] | X2 W | NO_BET / no ledger |
| 47107 | FC Tokyo vs Kyoto Sanga | 2-0 | Home W | Home -0.25 W [gate] | Over 2.5 L | Yes L [gate] | Away +1 L | 1X W | over_under Over 2.5 @ 1.682 L |
| 45761 | Birmingham City vs Wolverhampton Wanderers | 2-2 | Away L | Home +0.25 HW [gate] | Under 3.5 L [gate] | Yes W | Away +1 W [gate] | X2 W | 1x2 Away @ 2.31 L |
| 46759 | Chongqing Tonglianglong vs Shanghai Shenhua | 1-3 | Away W | Home +0.25 L [gate] | Over 2.5 W | Yes W | Away +1 W [gate] | X2 W | over_under Over 2.5 @ 1.681 W |
| 46080 | Hertha Berlin vs 1. FC Magdeburg | 2-1 | Home W | Away +0.25 L | Over 2.5 W | Yes W | Away +1 L | 1X W | NO_BET / no ledger |
| 46081 | SpVgg Greuther Fürth vs 1. FC Heidenheim 1846 | 0-1 | Away W | Home +0.25 L | Under 2.5 W [gate] | Yes L | Away +1 W [gate] | X2 W | NO_BET / no ledger |
| 46082 | VfL Osnabruck vs TSV Eintracht Braunschweig | 3-1 | Home W | Away +0.25 L | Over 2.5 W | Yes W | Home +1 W [gate] | 1X W | NO_BET / no ledger |
| 46247 | Cercle Brugge KSV vs KAA Gent | 0-3 | Away W | Home +0.25 L | Over 2.5 W | Yes L [gate] | Away +1 W [gate] | X2 W | over_under Over 2.5 @ 1.774 W |
| 46843 | Sønderjyske Fodbold vs AC Horsens | 2-5 | Away W | Home +0.25 L [gate] | Under 3.5 L | Yes W [gate] | Away +1 W | X2 W | 1x2 Away @ 3.13 W |
| 46762 | Tianjin Jinmen Tiger vs Zhejiang Professional FC | 2-1 | Home W | Away +0.75 HL [gate] | Over 2.5 W [gate] | Yes W | Home +1 W | 1X W | 1x2 Home @ 2.65 W |
| 46761 | Yunnan Yukun vs Liaoning Tieren | 5-0 | Home W | Home -0.25 W | Over 2.5 W [gate] | Yes L | Home -1 W | 1X W | 1x2 Home @ 1.749 W |
| 46760 | Henan vs Chengdu Rongcheng | 0-0 | Away L | Away -0.25 HL | Over 2.5 L | Yes L [gate] | Away +1 W | X2 W | 1x2 Away @ 2.689 L |
| 47265 | Örgryte IS vs Hammarby IF | 1-1 | Away L | Away -0.75 L [gate] | Over 3.5 L | Yes W | Home +1 W | X2 W | btts Yes @ 1.71 W |
| 46158 | Heerenveen vs AZ Alkmaar | 2-3 | Away W | Home +0.25 L [gate] | Over 2.5 W [gate] | Yes W | Home +1 L | X2 W | NO_BET / no ledger |
| 46159 | Telstar vs SC Cambuur | 2-2 | Away L | Home +0.25 HW [gate] | Over 2.5 W [gate] | Yes W | Away +1 W | X2 W | 1x2 Away @ 4.785 L |
| 48476 | KS Cracovia vs Górnik Zabrze | 0-1 | Away W | Home +0.25 L [gate] | Over 2.5 L | Yes L [gate] | Away +1 W | X2 W | 1x2 Away @ 2.71 W |
| 46160 | ADO Den Haag vs Fortuna Sittard | 2-3 | Away W | Home +0.25 L [gate] | Over 2.5 W [gate] | Yes W | Away +1 W | X2 W | 1x2 Away @ 3.395 W |
| 47266 | IF Brommapojkarna vs IF Elfsborg | 2-1 | Away L | Home +0.25 W | Over 2.5 W [gate] | Yes W | Home +1 W | X2 L | NO_BET / no ledger |
| 46844 | Odense Boldklub vs F.C. København | 0-5 | Away W | Home +0.25 L [gate] | Over 2.5 W [gate] | Yes L | Away +1 W [gate] | X2 W | NO_BET / no ledger |
| 46248 | KV Kortrijk vs Zulte-Waregem | 0-2 | Away W | Away -0.25 W | Over 2.5 L | Yes L | Away +1 W | X2 W | 1x2 Away @ 2.304 W |
| 46332 | Dynamo Makhachkala vs Rodina Moscow | 2-0 | Home W | Away +0.25 L [gate] | Under 3.5 W [gate] | Yes L | Away +1 L | 1X W | NO_BET / no ledger |
| 46047 | Hamburg SV vs Mainz | 0-5 | Away W | Home +0.25 L [gate] | Over 2.5 W [gate] | Yes L | Away +1 W [gate] | X2 W | 1x2 Away @ 2.522 W |
| 48559 | Al-Nasr Dubai vs Ajman | 1-2 | Home L | Away +0.25 W | Under 3.5 W | No L | Away +1 W | 1X L | btts No @ 2.25 L |
| 45691 | Everton vs Manchester United | 2-2 | Home L | Away +0.25 HW [gate] | Under 3.5 L | Yes W | Home +1 W | 1X W | 1x2 Home @ 3.555 L |
| 46015 | Frosinone vs Venezia | 3-2 | Home W | Away +0.25 L [gate] | Over 2.5 W [gate] | No L [gate] | Home +1 W | 1X W | 1x2 Home @ 2.752 W |
| 46016 | Parma vs Monza | 1-1 | Away L | Home +0.25 HW [gate] | Under 2.5 W | No L [gate] | Away +1 W | X2 W | 1x2 Away @ 2.976 L |
| 46116 | Troyes vs Strasbourg | 2-6 | Home L | Away +0.25 W [gate] | Over 2.5 W | Yes W | Home +1 L | 1X L | over_under Over 2.5 @ 1.867 W |
| 46249 | Anderlecht vs Racing Genk | 0-0 | Away L | Away -0.25 HL | Over 2.5 L | Yes L | Away +1 W | X2 W | 1x2 Away @ 3.01 L |
| 48472 | Lech Poznań vs Raków Częstochowa | 1-0 | Home W | Home -0.25 W | Over 2.5 L | Yes L [gate] | Away +1 L | 1X W | NO_BET / no ledger |
| 46017 | Bologna vs Sassuolo | 2-2 | Home L | Away +0.25 HW [gate] | Under 3.5 L | Yes W [gate] | Home +1 W [gate] | 1X W | NO_BET / no ledger |
| 46845 | Brøndby IF vs Randers FC | 0-3 | Home L | Home -0.25 L | Over 2.5 W [gate] | Yes L | Away +1 W | 1X L | NO_BET / no ledger |
| 48338 | NK Rudeš vs HNK Hajduk Split | 0-4 | Away W | Away -0.25 W [gate] | Over 2.5 W [gate] | Yes L [gate] | Home +1 L | X2 W | NO_BET / no ledger |
| 46048 | Eintracht Frankfurt vs FC Augsburg | 1-4 | Home L | Home -0.25 L | Over 2.5 W [gate] | Yes W | Home +1 L [gate] | 1X L | NO_BET / no ledger |
| 45692 | Arsenal vs Chelsea | 2-1 | Away L | Away -0.25 L | Under 3.5 W [gate] | Yes W | Away +1 L | X2 L | 1x2 Away @ 5.12 L |
| 47046 | Hellas Verona vs Arezzo | 5-0 | Away L | Home +0.25 W [gate] | Over 2.5 W [gate] | Yes L | Away +1 L | X2 L | 1x2 Away @ 4.9 L |
| 46117 | Angers vs Stade Rennais | 1-2 | Away W | Away -0.25 W | Over 2.5 W | Yes W [gate] | Away +1 W [gate] | X2 W | 1x2 Away @ 1.907 W |
| 47185 | Molde vs KFUM Oslo | 2-0 | Home W | Home -0.75 W | Over 2.5 L | Yes L | Home -1 W | 1X W | NO_BET / no ledger |
| 47151 | MVV Maastricht vs Roda JC Kerkrade | 1-1 | Away L | Home +0.25 HW [gate] | Over 2.5 L [gate] | Yes W [gate] | Away +1 W [gate] | X2 W | NO_BET / no ledger |
