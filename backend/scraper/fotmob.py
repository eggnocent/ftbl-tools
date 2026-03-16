"""
FotMob scraper — last starting lineup fallback.

Flow:
  1. Lookup FotMob team ID dari TEAMS dict (fuzzy match nama tim)
  2. GET /api/teams?id={team_id}&tab=fixtures  (no CF needed, plain HTTP)
  3. Ambil last finished match ID dari fixture list
  4. GET /api/matchDetails?matchId={id} via Playwright (CF bypass)
  5. Parse lineup → format standar {formation, starting, missing}
"""

import asyncio
import logging
import requests
from difflib import SequenceMatcher

logger = logging.getLogger(__name__)

# ─── Team ID mapping ──────────────────────────────────────────────────────────

TEAMS: dict[str, int] = {
    # ── Premier League (fotmob_league_id=47) ──────────────────────────────────
    "Arsenal":                   9825,
    "Manchester City":           8456,
    "Manchester United":         10260,
    "Aston Villa":               10252,
    "Chelsea":                   8455,
    "Liverpool":                 8650,
    "Brentford":                 9937,
    "Everton":                   8668,
    "AFC Bournemouth":           8678,
    "Fulham":                    9879,
    "Sunderland":                8472,
    "Newcastle United":          10261,
    "Crystal Palace":            9826,
    "Brighton & Hove Albion":    10204,
    "Leeds United":              8463,
    "Tottenham Hotspur":         8586,
    "Nottingham Forest":         10203,
    "West Ham United":           8654,
    "Burnley":                   8191,
    "Wolverhampton Wanderers":   8602,
    # ── Championship (fotmob_league_id=48) ───────────────────────────────────
    "Coventry City":             8669,
    "Middlesbrough":             8549,
    "Millwall":                  10004,
    "Ipswich Town":              9902,
    "Hull City":                 8667,
    "Wrexham":                   9841,
    "Southampton":               8466,
    "Derby County":              10170,
    "Watford":                   9817,
    "Birmingham City":           8658,
    "Swansea City":              10003,
    "Bristol City":              8427,
    "Sheffield United":          8657,
    "Preston North End":         8411,
    "Norwich City":              9850,
    "Stoke City":                10194,
    "Charlton Athletic":         8451,
    "Queens Park Rangers":       10172,
    "Portsmouth":                8462,
    "Blackburn Rovers":          8655,
    "Leicester City":            8197,
    "Oxford United":             8653,
    "West Bromwich Albion":      8659,
    "Sheffield Wednesday":       10163,
    # ── League One (fotmob_league_id=108) ────────────────────────────────────
    "Lincoln City":              8430,
    "Cardiff City":              8344,
    "Bolton Wanderers":          8559,
    "Bradford City":             8484,
    "Stockport County":          10007,
    "Huddersfield Town":         9796,
    "Reading":                   9798,
    "Stevenage":                 10253,
    "Wycombe Wanderers":         8676,
    "Plymouth Argyle":           8401,
    "AFC Wimbledon":             158319,
    "Luton Town":                8346,
    "Barnsley":                  8283,
    "Peterborough United":       8677,
    "Mansfield Town":            9818,
    "Exeter City":               9833,
    "Burton Albion":             9792,
    "Doncaster Rovers":          9903,
    "Leyton Orient":             8351,
    "Wigan Athletic":            8528,
    "Blackpool":                 8483,
    "Rotherham United":          8119,
    "Northampton Town":          8651,
    "Port Vale":                 9799,
    # ── League Two (fotmob_league_id=109) ────────────────────────────────────
    "Bromley":                   45729,
    "Milton Keynes Dons":        8645,
    "Cambridge United":          9834,
    "Notts County":              9819,
    "Swindon Town":              9795,
    "Salford City":              282326,
    "Grimsby Town":              10005,
    "Chesterfield":              9786,
    "Crewe Alexandra":           9784,
    "Barnet":                    8175,
    "Walsall":                   10006,
    "Colchester United":         8416,
    "Fleetwood Town":            45723,
    "Oldham Athletic":           9785,
    "Accrington Stanley":        8671,
    "Gillingham":                10173,
    "Shrewsbury Town":           9896,
    "Cheltenham Town":           8680,
    "Bristol Rovers":            10104,
    "Tranmere Rovers":           8313,
    "Crawley Town":              8647,
    "Barrow":                    6350,
    "Newport County":            10262,
    "Harrogate Town":            7946,
    # ── La Liga (fotmob_league_id=87) ────────────────────────────────────────
    "Barcelona":                 8634,
    "Real Madrid":               8633,
    "Atletico Madrid":           9906,
    "Villarreal":                10205,
    "Real Betis":                8603,
    "Celta Vigo":                9910,
    "Espanyol":                  8558,
    "Real Sociedad":             8560,
    "Getafe":                    8305,
    "Athletic Club":             8315,
    "Osasuna":                   8371,
    "Valencia":                  10267,
    "Rayo Vallecano":            8370,
    "Sevilla":                   8302,
    "Girona":                    7732,
    "Deportivo Alaves":          9866,
    "Elche":                     10268,
    "Mallorca":                  8661,
    "Levante":                   8581,
    "Real Oviedo":               8670,
    # ── La Liga 2 (fotmob_league_id=140) ─────────────────────────────────────
    "Racing Santander":          8696,
    "Almeria":                   9865,
    "Castellon":                 10279,
    "Deportivo La Coruna":       9783,
    "Las Palmas":                8306,
    "Malaga":                    9864,
    "Burgos CF":                 7876,
    "AD Ceuta FC":               357259,
    "Sporting Gijon":            9869,
    "Eibar":                     8372,
    "Cordoba":                   7869,
    "FC Andorra":                494050,
    "Real Sociedad B":           161744,
    "Albacete":                  8393,
    "Granada":                   7878,
    "Cadiz":                     8385,
    "Leganes":                   7854,
    "Real Valladolid":           10281,
    "SD Huesca":                 96925,
    "Cultural Leonesa":          1753,
    "Real Zaragoza":             8394,
    "CD Mirandes":               4032,
    # ── Serie A (fotmob_league_id=55) ────────────────────────────────────────
    "Inter":                     8636,
    "Milan":                     8564,
    "Napoli":                    9875,
    "Como":                      10171,
    "Roma":                      8686,
    "Juventus":                  9885,
    "Atalanta":                  8524,
    "Bologna":                   9857,
    "Sassuolo":                  7943,
    "Lazio":                     8543,
    "Udinese":                   8600,
    "Parma":                     10167,
    "Genoa":                     10233,
    "Cagliari":                  8529,
    "Torino":                    9804,
    "Lecce":                     9888,
    "Fiorentina":                8535,
    "Cremonese":                 7801,
    "Hellas Verona":             9876,
    "Pisa":                      6479,
    # ── Serie B (fotmob_league_id=86) ────────────────────────────────────────
    "Venezia":                   7881,
    "Monza":                     6504,
    "Frosinone":                 9891,
    "Palermo":                   8540,
    "Catanzaro":                 10168,
    "Modena":                    9887,
    "Juve Stabia":               6106,
    "Cesena":                    584022,
    "Sudtirol":                  189475,
    "Padova":                    583944,
    "Avellino":                  6722,
    "Carrarese":                 6488,
    "Empoli":                    8534,
    "Virtus Entella":            208932,
    "Mantova":                   9889,
    "Sampdoria":                 9882,
    "Reggiana":                  6500,
    "Spezia":                    9881,
    "Bari":                      9976,
    "Pescara":                   9878,
    # ── Bundesliga (fotmob_league_id=54) ─────────────────────────────────────
    "Bayern München":            9823,
    "Borussia Dortmund":         9789,
    "Hoffenheim":                8226,
    "VfB Stuttgart":             10269,
    "RB Leipzig":                178475,
    "Bayer Leverkusen":          8178,
    "Eintracht Frankfurt":       9810,
    "Freiburg":                  8358,
    "Augsburg":                  8406,
    "Hamburger SV":              9790,
    "Union Berlin":              8149,
    "Borussia Mönchengladbach":  9788,
    "Werder Bremen":             8697,
    "1. FC Köln":                8722,
    "Mainz 05":                  9905,
    "St. Pauli":                 8152,
    "Wolfsburg":                 8721,
    "FC Heidenheim":             94937,
    # ── 2. Bundesliga (fotmob_league_id=146) ─────────────────────────────────
    "Schalke 04":                10189,
    "Darmstadt":                 8262,
    "Elversberg":                8232,
    "Paderborn":                 8460,
    "Hannover 96":               9904,
    "Hertha BSC":                8177,
    "Kaiserslautern":            8350,
    "Karlsruher SC":             8295,
    "Bochum":                    9911,
    "Fortuna Düsseldorf":        8194,
    "1. FC Nürnberg":            8165,
    "Arminia Bielefeld":         9912,
    "Dynamo Dresden":            8480,
    "Preussen Münster":          8171,
    "Eintracht Braunschweig":    9776,
    "Greuther Fürth":            8357,
    "Holstein Kiel":             8150,
    "1. FC Magdeburg":           8188,
    # ── Ligue 1 (fotmob_league_id=53) ────────────────────────────────────────
    "Paris Saint-Germain":       9847,
    "Lens":                      8588,
    "Marseille":                 8592,
    "Lyon":                      9748,
    "Rennes":                    9851,
    "Lille":                     8639,
    "Monaco":                    9829,
    "Strasbourg":                9848,
    "Brest":                     8521,
    "Lorient":                   8689,
    "Angers":                    8121,
    "Toulouse":                  9941,
    "Paris FC":                  6379,
    "Le Havre":                  9746,
    "Nice":                      9831,
    "Auxerre":                   8583,
    "Nantes":                    9830,
    "Metz":                      8550,
    # ── Ligue 2 (fotmob_league_id=110) ───────────────────────────────────────
    "Troyes":                    10242,
    "Saint-Etienne":             9853,
    "Le Mans":                   8682,
    "Reims":                     9837,
    "Red Star":                  6390,
    "Rodez":                     4120,
    "Dunkerque":                 47214,
    "Annecy FC":                 293352,
    "Montpellier":               10249,
    "Guingamp":                  9747,
    "Pau":                       6355,
    "Boulogne":                  4170,
    "Grenoble":                  9855,
    "Clermont Foot":             8311,
    "Nancy":                     8481,
    "Amiens":                    8587,
    "Laval":                     7853,
    "SC Bastia":                 7794,
    # ── Süper Lig (fotmob_league_id=71) ──────────────────────────────────────
    "Alanyaspor":                4678,
    "Antalyaspor":               1931,
    "Başakşehir":                1933,
    "Beşiktaş":                  10188,
    "Eyüpspor":                  4681,
    "Fatih Karagümrük":          2088,
    "Fenerbahçe":                8695,
    "Galatasaray":               8637,
    "Gaziantep FK":              4081,
    "Gençlerbirliği":            7800,
    "Göztepe":                   1925,
    "Kasımpaşa":                 4685,
    "Kayserispor":               10182,
    "Kocaelispor":               1569,
    "Konyaspor":                 8622,
    "Rizespor":                  2166,
    "Samsunspor":                9750,
    "Trabzonspor":               9752,
    # ── Primeira Liga (fotmob_league_id=61) ──────────────────────────────────
    "AVS Futebol SAD":           1889,
    "Alverca":                   9780,
    "Arouca":                    158085,
    "Benfica":                   9772,
    "Braga":                     10264,
    "Casa Pia AC":               212821,
    "Estoril":                   7842,
    "Estrela da Amadora":        1074320,
    "FC Porto":                  9773,
    "Famalicao":                 1634,
    "Gil Vicente":               9764,
    "Moreirense":                8348,
    "Nacional":                  10214,
    "Rio Ave":                   7841,
    "Santa Clara":               1567,
    "Sporting CP":               9768,
    "Tondela":                   188163,
    "Vitoria de Guimaraes":      7844,
    # ── Eredivisie (fotmob_league_id=57) ─────────────────────────────────────
    "AZ Alkmaar":                10229,
    "Ajax":                      8593,
    "FC Groningen":              8674,
    "FC Twente":                 8611,
    "FC Utrecht":                9908,
    "Feyenoord":                 10235,
    "Fortuna Sittard":           6422,
    "Go Ahead Eagles":           6433,
    "Heracles":                  9791,
    "NAC Breda":                 9761,
    "NEC Nijmegen":              8464,
    "PSV Eindhoven":             8640,
    "SC Heerenveen":             10228,
    "Sparta Rotterdam":          8614,
    # ── Scottish Premiership (fotmob_league_id=64) ────────────────────────────
    "Aberdeen":                  8485,
    "Celtic":                    9925,
    "Dundee FC":                 8284,
    "Dundee United":             9938,
    "Hearts":                    9860,
    "Hibernian":                 10251,
    "Kilmarnock":                8597,
    "Livingston":                8282,
    "Motherwell":                9927,
    "Rangers":                   8548,
    "St. Mirren":                9800,
    # ── Pro League Belgium (fotmob_league_id=40) ──────────────────────────────
    "Union St.Gilloise":         7978,
    "Club Brugge":               8342,
    "St.Truiden":                9997,
    "Anderlecht":                8635,
    "KV Mechelen":               8203,
    "Gent":                      9991,
    "Standard Liege":            9985,
    "Genk":                      9987,
    "Westerlo":                  10001,
    "Royal Antwerp":             9988,
    "Sporting Charleroi":        9986,
    "Zulte Waregem":             10000,
    "OH Leuven":                 1773,
    "Cercle Brugge":             9984,
    "RAAL La Louviere":          1218969,
    "FCV Dender EH":             7947,
    # ── Hungarian NB I (fotmob_league_id=212) ────────────────────────────────
    "Debrecen":                  8369,
    "Diosgyori VTK":             2476,
    "Ferencvaros":               8222,
    "Kisvarda":                  465382,
    "MTK Budapest":              7778,
    "Nyiregyhaza Spartacus FC":  2035,
    "Paksi SE":                  7986,
    "Puskas FC Academy":         355346,
    "Ujpest":                    8043,
    "Zalaegerszeg":              1667,
    # ── Champions League extras (fotmob_league_id=42) ────────────────────────
    "Olympiacos":                8638,
    "Qarabag FK":                7981,
    "Bodø/Glimt":                8402,
    "Pafos FC":                  2137,
    "Kairat Almaty":             8037,
    "Slavia Prague":             7787,
    "FC København":              8391,
    # ── Europa League extras (fotmob_league_id=73) ───────────────────────────
    "FC Midtjylland":            8113,
    "Viktoria Plzen":            6033,
    "FK Crvena Zvezda":          8687,
    "PAOK Thessaloniki":         8619,
    "Panathinaikos":             10200,
    "Ludogorets Razgrad":        210173,
    "Dinamo Zagreb":             10156,
    "Brann":                     8468,
    "Young Boys":                10192,
    "Sturm Graz":                10014,
    "FCSB":                      9723,
    "Basel":                     9931,
    "Salzburg":                  10013,
    "Malmö FF":                  10237,
    "Maccabi Tel Aviv":          7855,
    # ── Conference League extras (fotmob_league_id=10216) ────────────────────
    "Raków Częstochowa":         4024,
    "AEK Athens":                8563,
    "Sparta Prague":             10247,
    "Shakhtar Donetsk":          9728,
    "AEK Larnaca":               7797,
    "Lausanne":                  7730,
    "Lech Poznan":               2182,
    "NK Celje":                  4622,
    "Rijeka":                    10162,
    "Jagiellonia Bialystok":     1957,
    "Omonia Nicosia":            8044,
    "Dynamo Kyiv":               8688,
    "Legia Warszawa":            8673,
    "Slovan Bratislava":         6019,
    "Breidablik":                8332,
    "Shamrock Rovers":           4131,
    "Häcken":                    8428,
    "Rapid Wien":                10015,
    # ── HNL - Croatian Supersport HNL (fotmob_league_id=252) ─────────────────
    "Hajduk Split":              10154,
    "HNK Hajduk Split":          10154,
    "HNK Gorica":                206560,
    "NK Istra 1961":             6038,
    "NK Lokomotiva":             175388,
    "NK Lokomotiva Zagreb":      175388,
    "NK Varazdin":               10165,
    "NK Varaždin":               10165,
    "Osijek":                    10157,
    "NK Osijek":                 10157,
    "Slaven":                    1581,
    "NK Slaven Belupo":          1581,
    "Vukovar 91":                45228,
    # ── Eerste Divisie (fotmob_league_id=111) ────────────────────────────────
    "ADO Den Haag":              10217,
    "Cambuur":                   7788,
    "De Graafschap":             8526,
    "Jong PSV":                  455494,
    "Willem II":                 8525,
    "Almere City FC":            4116,
    "RKC Waalwijk":              10219,
    "Roda JC Kerkrade":          9803,
    "FC Dordrecht":              6631,
    "FC Den Bosch":              9835,
    "FC Eindhoven":              6416,
    "VVV-Venlo":                 9839,
    "FC Emmen":                  6660,
    "Jong FC Utrecht":           278960,
    "MVV Maastricht":            9838,
    "Helmond Sport":             6417,
    "Vitesse":                   8277,
    "Jong AZ Alkmaar":           681217,
    "Jong Ajax":                 163363,
    "TOP Oss":                   7781,
    # ── Swiss Super League (fotmob_league_id=69) ─────────────────────────────
    "FC Zürich":                 10243,
    "FC Zurich":                 10243,
    "Grasshopper":               9956,
    "Lugano":                    7896,
    "Luzern":                    10199,
    "Servette":                  9777,
    "Sion":                      10179,
    "St. Gallen":                10190,
    "Thun":                      10191,
    "Winterthur":                7894,
    # ── Romanian Superliga (fotmob_league_id=189) ─────────────────────────────
    "CFR Cluj":                  9731,
    "Rapid Bucuresti":           9738,
    "Universitatea Craiova":     480286,
    "Universitatea Cluj":        89022,
    "Dinamo Bucuresti":          10271,
    "Petrolul Ploiesti":         188187,
    "UTA Arad":                  584663,
    "FC Arges Pitesti":          9732,
    "Botosani":                  188191,
    "FCV Farul Constanta":       210132,
    "Hermannstadt":              864269,
    "Otelul Galati":             9736,
    "FC Metaloglobus Bucuresti": 404509,
    "FC Unirea Slobozia":        364411,
    "Csikszereda Miercurea Ciuc":583690,
    # ── Israeli Premier League / Ligat ha'Al (fotmob_league_id=127) ──────────
    "Beitar Jerusalem":          8173,
    "Hapoel Beer Sheva":         9754,
    "Hapoel Haifa":              8301,
    "Maccabi Haifa":             10185,
    "Maccabi Netanya":           1832,
    "Hapoel Tel Aviv":           10181,
    "Hapoel Jerusalem FC":       459591,
    "Hapoel Petah Tikva":        9755,
    "Hapoel Ironi Kiryat Shmona":2095,
    "Bnei Sakhnin":              8718,
    "FC Ashdod":                 6203,
    "Ironi Tiberias":            543580,
    "Maccabi Bnei Raina":        1121750,
    # ── Persian Gulf Pro League (fotmob_league_id=523) ────────────────────────
    "Esteghlal":                 101614,
    "Persepolis":                101610,
    "Sepahan":                   101611,
    "Tractor":                   176352,
    "Zob Ahan":                  101618,
    "Foolad Khuzestan":          139914,
    "Gol Gohar":                 389880,
    "Paykan":                    101619,
    "Malavan":                   101612,
    "Esteghlal Khuzestan":       394619,
    "Fajr Sepasi":               101623,
    "Aluminium Arak":            664861,
    "Mes Rafsanjan":             394620,
    "Kheybar Khorramabad":       664862,
    "Shams Azar Qazvin":         1303998,
    "Chadormalu Ardakan SC":     1396532,
    # ── Qatar Stars League (fotmob_league_id=535) ─────────────────────────────
    "Al-Sadd":                   101895,
    "Al-Duhail SC":              203826,
    "Al-Rayyan":                 101898,
    "Al-Ahli":                   179097,
    "Al-Arabi":                  101899,
    "Al-Gharafa":                101897,
    "Al-Wakrah":                 101901,
    "Qatar SC":                  101900,
    "Al-Sailiya":                101905,
    "Umm Salal":                 101903,
    "Al-Shamal":                 101904,
    "Al-Shahaniya":              568590,
    # ── Arabian Gulf League / UAE Pro League (fotmob_league_id=538) ───────────
    "Al-Ain":                    102117,
    "Al-Jazira":                 102101,
    "Shabab Al-Ahli Dubai FC":   102119,
    "Al-Wahda":                  102122,
    "Al-Wasl":                   102111,
    "Al-Nasr SC":                102123,
    "Al-Dhafra":                 102118,
    "Baniyas":                   182933,
    "Sharjah Cultural Club":     102124,
    "Ajman":                     149994,
    "Al Ittihad Kalba":          209190,
    "Dibba Al Fujairah":         391664,
    "Khorfakkan":                149993,
    "Al Bataeh":                 1112866,
    # ── Fortuna Liga / Czech 1. Liga (fotmob_league_id=122) ───────────────────
    "Banik Ostrava":             6362,
    "Bohemians 1905":            1670,
    "Dukla Praha":               88657,
    "FC Zlin":                   1860,
    "Hradec Kralove":            1712,
    "Jablonec":                  7758,
    "Karvina":                   143833,
    "Mlada Boleslav":            10180,
    "Pardubice":                 2406,
    "Sigma Olomouc":             6461,
    "Slovacko":                  2021,
    "Slovan Liberec":            10245,
    "Teplice":                   4721,
    # ── SuperLiga / Serbian Superliga (fotmob_league_id=182) ──────────────────
    "Partizan Beograd":          7998,
    "Vojvodina":                 6406,
    "Cukaricki":                 6374,
    "Radnicki Nis":              6410,
    "FK Radnicki 1923":          1675,
    "OFK Beograd":               8692,
    "Napredak":                  6050,
    "Novi Pazar":                187854,
    "TSC Backa Topola":          676140,
    "FK Spartak Subotica":       176525,
    "FK Radnik Surdulica":       463461,
    "FK IMT Beograd":            568569,
    "Javor":                     2391,
    "Mladost Lucani":            1739,
    "Zeleznicar Pancevo":        676141,
    # ── J1 League (fotmob_league_id=223) ──────────────────────────────────────
    "Kashima Antlers":           4397,
    "Urawa Red Diamonds":        6244,
    "Kawasaki Frontale":         6304,
    "Yokohama F.Marinos":        6581,
    "Gamba Osaka":               6582,
    "Cerezo Osaka":              4692,
    "Nagoya Grampus":            8006,
    "Vissel Kobe":               4688,
    "FC Tokyo":                  4399,
    "Sanfrecce Hiroshima":       6224,
    "Kashiwa Reysol":            8699,
    "Avispa Fukuoka":            8270,
    "Kyoto Sanga FC":            8542,
    "Tokyo Verdy":               6223,
    "Shimizu S-Pulse":           4426,
    "JEF United Chiba":          9756,
    "Fagiano Okayama FC":        164739,
    "Machida Zelvia":            194011,
    "V-Varen Nagasaki":          194016,
    "Mito Hollyhock":            162195,
    # ── K League 1 (fotmob_league_id=9080) ────────────────────────────────────
    "Jeonbuk Hyundai Motors FC": 46038,
    "Ulsan HD FC":               133896,
    "FC Seoul":                  92630,
    "Pohang Steelers":           109373,
    "Jeju SK":                   133898,
    "Incheon United":            133895,
    "Daejeon Hana Citizen":      133900,
    "Gwangju FC":                245905,
    "Gangwon FC":                164734,
    "Gimcheon Sangmu":           133901,
    "Bucheon FC 1995":           429441,
    "FC Anyang":                 429440,
    # ── Saudi Pro League (fotmob_league_id=536) ────────────────────────────────
    "Al Hilal":                  2529,
    "Al Nassr FC":               101918,
    "Al Ittihad":                8577,
    "Al Ahli":                   2530,
    "Al-Ettifaq":                101915,
    "Al Fateh FC":               177356,
    "Al-Fayha":                  582749,
    "Al Hazem":                  101911,
    "Al Qadsiah":                101919,
    "Al-Taawoun":                205686,
    "Al Shabab":                 101916,
    "Al Riyadh":                 582739,
    "Al Khaleej":                550433,
    "Al Akhdoud":                582759,
    "Damac FC":                  582823,
    "Al Kholood":                1523706,
    "Al Najma":                  1523707,
    "Neom SC":                   1699505,
    # ── Brasileirão Série A (fotmob_league_id=268) ────────────────────────────
    "Flamengo":                  9770,
    "Palmeiras":                 10283,
    "Atletico MG":               10272,
    "Atletico Mineiro":          10272,
    "Fluminense":                9863,
    "Corinthians":               9808,
    "Gremio":                    9769,
    "Sao Paulo":                 10277,
    "Internacional":             8702,
    "Athletico Paranaense":      10273,
    "Botafogo RJ":               8517,
    "Cruzeiro":                  9781,
    "Vasco da Gama":             10276,
    "Santos FC":                 8514,
    "Bahia":                     7877,
    "Red Bull Bragantino":       109705,
    "Vitoria":                   7733,
    "Coritiba":                  9767,
    "Mirassol":                  163782,
    "Chapecoense AF":            197693,
    "Remo":                      1626,
    # ── Allsvenskan (fotmob_league_id=67) ─────────────────────────────────────
    "AIK":                       8349,
    "Djurgården":                9802,
    "IFK Göteborg":              9893,
    "Elfsborg":                  8014,
    "Hammarby":                  8248,
    "Kalmar FF":                 9892,
    "Mjällby":                   8127,
    "Sirius":                    6694,
    "Degerfors":                 6544,
    "GAIS":                      8297,
    "Halmstads BK":              8310,
    "Brommapojkarna":            8501,
    "Västerås SK":               6194,
    "Örgryte":                   10002,
    # ── Austrian Bundesliga (fotmob_league_id=38) ─────────────────────────────
    "LASK":                      9977,
    "Austria Wien":              10011,
    "Wolfsberger AC":            1954,
    "Wolfsberg":                 1954,
    "Hartberg":                  10056,
    "Altach":                    10008,
    "Grazer AK":                 10012,
    "Ried":                      10017,
    "WSG Tirol":                 1583,
    "BW Linz":                   2433,
    # ── Greek Super League 1 (fotmob_league_id=135) ───────────────────────────
    "Aris Thessaloniki":         8239,
    "AE Larissa":                8120,
    "Atromitos":                 10187,
    "Asteras Tripolis":          80654,
    "OFI Crete":                 7753,
    "Levadiakos":                4493,
    "Panetolikos":               162386,
    "NFC Volos":                 885256,
    "Kifisia FC":                488099,
    "Panserraikos FC":           104814,
    # ── Russian Premier League (fotmob_league_id=63) ──────────────────────────
    "CSKA Moscow":               9760,
    "Spartak Moscow":            8643,
    "Zenit St. Petersburg":      8698,
    "Lokomotiv Moscow":          8710,
    "Dinamo Moscow":             9763,
    "FC Krasnodar":              168719,
    "FC Rostov":                 8705,
    "Rubin Kazan":               8683,
    "FK Akhmat":                 8708,
    "Krylya Sovetov Samara":     8709,
    "FC Orenburg":               132286,
    "PFC Sochi":                 195601,
    "Nizhny Novgorod":           657508,
    "Baltika":                   49694,
    "Akron Togliatti":           1068364,
    "Dynamo Makhachkala":        1068353,
    # ── Danish Superliga / Superligaen (fotmob_league_id=46) ──────────────────
    "Brøndby IF":                8595,
    "AGF":                       8071,
    "Nordsjælland":              10202,
    "Silkeborg":                 8415,
    "OB":                        8414,
    "Randers FC":                8410,
    "Viborg":                    9939,
    "Sønderjyske":               8487,
    "Vejle Boldklub":            8231,
    "Fredericia":                8454,
    # ── Eliteserien (fotmob_league_id=59) ─────────────────────────────────────
    "Rosenborg":                 8422,
    "Molde":                     9917,
    "Viking":                    8478,
    "Vålerenga":                 8007,
    "Lillestrøm":                8476,
    "Tromsø":                    8608,
    "Sarpsborg 08":              8509,
    "Kristiansund BK":           8605,
    "Hamarkameratene":           8448,
    "Fredrikstad":               8417,
    "Start":                     9919,
    "Sandefjord":                8609,
    "Aalesund":                  8404,
    "KFUM":                      2305,
    # ── Ekstraklasa (fotmob_league_id=196) ────────────────────────────────────
    "Lechia Gdansk":             8030,
    "Pogoń Szczecin":            8023,
    "Wisła Płock":               8243,
    "Widzew Łódź":               8024,
    "Górnik Zabrze":             8020,
    "Zagłębie Lubin":            8021,
    "Cracovia":                  2186,
    "Piast Gliwice":             8028,
    "Korona Kielce":             8245,
    "GKS Katowice":              4023,
    "Motor Lublin":              89466,
    "Radomiak Radom":            5769,
    "Arka Gdynia":               8322,
    "Termalica Nieciecza":       177361,
    # ── MLS (fotmob_league_id=130) ────────────────────────────────────────────
    "LA Galaxy":                 6637,
    "Inter Miami CF":            960720,
    "Seattle Sounders FC":       130394,
    "Portland Timbers":          307690,
    "Atlanta United":            773958,
    "LAFC":                      867280,
    "Los Angeles FC":            867280,
    "New York City FC":          546238,
    "Red Bull New York":         6514,
    "New York Red Bulls":        6514,
    "Philadelphia Union":        191716,
    "Columbus Crew":             6001,
    "Chicago Fire FC":           6397,
    "Sporting Kansas City":      6604,
    "Toronto FC":                56453,
    "FC Dallas":                 6399,
    "Minnesota United":          207242,
    "Colorado Rapids":           8314,
    "Nashville SC":              915807,
    "CF Montreal":               161195,
    "San Jose Earthquakes":      6603,
    "DC United":                 6602,
    "Houston Dynamo FC":         8259,
    "FC Cincinnati":             722265,
    "Real Salt Lake":            6606,
    "Orlando City":              267810,
    "New England Revolution":    6580,
    "Austin FC":                 1218886,
    "Charlotte FC":              1323940,
    "St. Louis City":            1427963,
    "Vancouver Whitecaps":       307691,
    "San Diego FC":              1701119,
    # ── Liga MX (fotmob_league_id=230) ────────────────────────────────────────
    "CF America":                6576,
    "Club America":              6576,
    "Chivas":                    7807,
    "Guadalajara":               7807,
    "Cruz Azul":                 6578,
    "Monterrey":                 7849,
    "Tigres":                    8561,
    "Pachuca":                   7848,
    "Atlas":                     6577,
    "Santos Laguna":             7857,
    "Leon":                      1841,
    "Toluca":                    6618,
    "Pumas":                     1946,
    "Atletico de San Luis":      6358,
    "Necaxa":                    1842,
    "Puebla":                    7847,
    "Queretaro FC":              1943,
    "Tijuana":                   162418,
    "FC Juarez":                 649424,
    "Mazatlan FC":               1170234,
    # ── Chilean Primera División (fotmob_league_id=273) ───────────────────────
    "Colo Colo":                 7815,
    "Universidad de Chile":      6310,
    "Universidad Catolica":      6458,
    "Huachipato":                4056,
    "Cobresal":                  4055,
    "Audax Italiano":            4058,
    "O'Higgins":                 6296,
    "Coquimbo Unido":            4062,
    "Palestino":                 6455,
    "Union La Calera":           192435,
    "Everton CD":                1890,
    "La Serena":                 1891,
    "Universidad de Concepcion": 4054,
    "Deportes Limache":          584840,
    "Deportes Concepcion":       4134,
    "Ñublense":                  49559,
    # ── A-League Men (fotmob_league_id=113) ───────────────────────────────────
    "Melbourne City FC":         203576,
    "Melbourne Victory":         6230,
    "Sydney FC":                 10164,
    "Western Sydney Wanderers FC":323834,
    "Brisbane Roar FC":          8118,
    "Adelaide United":           8008,
    "Central Coast Mariners":    8164,
    "Perth Glory":               7961,
    "Wellington Phoenix":        78785,
    "Newcastle Jets":            6454,
    "Macarthur FC":              1209973,
    "Auckland FC":               1642068,
    # ── Thai League 1 (fotmob_league_id=8984) ─────────────────────────────────
    "Buriram United":            165243,
    "BG Pathum United":          165250,
    "Muang Thong United":        165251,
    "Bangkok United":            102231,
    "Chiangrai United":          243243,
    "Port FC":                   165255,
    "Chonburi FC":               109378,
    "Ratchaburi FC":             421346,
    "Prachuap FC":               585025,
    "Nakhon Ratchasima FC":      554037,
    "Sukhothai FC":              584943,
    "Uthai Thani FC":            561565,
    "Rayong FC":                 584984,
    "Ayutthaya United FC":       1110271,
    "Lamphun Warrior":           584947,
    "Kanchanaburi Power":        1513933,
    # ── Egyptian Premier League (fotmob_league_id=519) ────────────────────────
    "Al Ahly SC":                101745,
    "Zamalek SC":                80591,
    "Pyramids FC":               517894,
    "Ismaily SC":                101746,
    "Al Masry SC":               101762,
    "Ghazl Al Mahalla":          101752,
    "Ceramica Cleopatra":        608449,
    "ENPPI":                     101754,
    "El Gouna FC":               178268,
    "Smouha SC":                 205189,
    "Tala'ea El Gaish":          101747,
    "National Bank":             687954,
    "Petrojet":                  103017,
    "Haras El Hodoud":           101767,
    "Al Ittihad Alexandria":     101766,
    "Al Mokawloon Al Arab":      101757,
    "Pharco FC":                 581345,
    "Wadi Degla FC":             205190,
    "Modern Sport FC":           797212,
    "Kahrbaa Ismailia":          316480,
    "ZED FC":                    585662,
    # ── Liga BetPlay / Primera A Colombia (fotmob_league_id=274) ─────────────
    "Atletico Nacional":         6368,
    "Independiente Medellin":    2528,
    "Junior FC":                 2254,
    "America de Cali":           10280,
    "Millonarios":               4403,
    "Santa Fe":                  7818,
    "Deportivo Cali":            6387,
    "Tolima":                    1894,
    "Bucaramanga":               4401,
    "Deportivo Pereira":         4404,
    "Once Caldas":               6024,
    "Deportivo Pasto":           4405,
    "Aguilas Doradas":           193025,
    "Alianza FC":                193029,
    "CD Jaguares":               424270,
    "Chico FC":                  6255,
    "Fortaleza FC":              244167,
    # ── Liga Profesional Argentina (fotmob_league_id=112) ────────────────────
    "River Plate":               10076,
    "Boca Juniors":              10077,
    "Racing Club":               10080,
    "Independiente":             10078,
    "San Lorenzo":               10083,
    "Rosario Central":           10084,
    "Estudiantes":               10094,
    "Huracan":                   10081,
    "Lanus":                     10082,
    "Velez Sarsfield":           10079,
    "Talleres":                  10101,
    "Belgrano":                  10092,
    "Newell's Old Boys":         10201,
    "Atletico Tucuman":          161727,
    "Defensa y Justicia":        161730,
    "Tigre":                     89396,
    "Union":                     10096,
    "Banfield":                  10087,
    "Argentinos Juniors":        10086,
    "Sarmiento":                 202757,
    "Gimnasia LP":               10103,
    "Aldosivi":                  161728,
    "Barracas Central":          213534,
    "Independiente Rivadavia":   161729,
    "Club Atletico Platense":    10089,
    "Instituto":                 10090,
    "Central Cordoba de Santiago":213596,
    "Deportivo Riestra":         298629,
    "Estudiantes de Rio Cuarto": 213591,
    "Gimnasia Mendoza":          568727,
}

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0",
    "Accept":     "application/json",
    "Referer":    "https://www.fotmob.com/",
}
_API = "https://www.fotmob.com/api"


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _fuzzy(a: str, b: str) -> float:
    a, b = a.lower().strip(), b.lower().strip()
    ratio = SequenceMatcher(None, a, b).ratio()
    if a in b or b in a:
        ratio = max(ratio, 0.85)
    return ratio


def _find_team_id(team_name: str) -> int | None:
    """Lookup team ID — exact match dulu, lalu fuzzy."""
    if team_name in TEAMS:
        return TEAMS[team_name]
    best, best_id = 0.0, None
    for name, tid in TEAMS.items():
        s = _fuzzy(team_name, name)
        if s > best:
            best, best_id = s, tid
    if best >= 0.65:
        logger.info(f"[FotMob] Fuzzy match '{team_name}' → score={best:.2f}, id={best_id}")
        return best_id
    logger.warning(f"[FotMob] Team '{team_name}' tidak ditemukan (best={best:.2f})")
    return None


def _get_recent_matches(team_id: int, max_results: int = 5) -> list[tuple[int, str]]:
    """
    Ambil list (match_id, page_url) dari match terakhir yang sudah selesai.
    Mengembalikan beberapa kandidat agar bisa dicoba satu per satu.
    """
    try:
        r = requests.get(
            f"{_API}/teams?id={team_id}&tab=fixtures",
            headers=_HEADERS,
            timeout=10,
        )
        if not r.ok:
            logger.warning(f"[FotMob] Team {team_id} fixtures → {r.status_code}")
            return []
        d = r.json()
        fixtures = (d.get("fixtures") or {}).get("allFixtures", {}).get("fixtures", [])
        results = []
        for match in fixtures:
            status = match.get("status") or {}
            if status.get("finished") and match.get("pageUrl"):
                results.append((match["id"], match["pageUrl"]))
                if len(results) >= max_results:
                    break
        return results
    except Exception as e:
        logger.warning(f"[FotMob] Gagal get fixtures team {team_id}: {e}")
        return []


# ─── Match detail via Playwright (CF bypass) ──────────────────────────────────

async def _fetch_lineup_from_page(context, page_url: str, match_id: int) -> dict:
    """Buka satu halaman FotMob dan ekstrak lineup dari __NEXT_DATA__."""
    import re as _re
    import json as _json

    page = await context.new_page()
    html = ""
    try:
        await page.goto(
            f"https://www.fotmob.com{page_url}",
            wait_until="commit",
            timeout=20000,
        )
        await asyncio.sleep(2)
        html = await page.content()
    except Exception as e:
        logger.debug(f"[FotMob] Timeout/error {page_url}: {e}")
        return {}
    finally:
        await page.close()

    m = _re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, _re.DOTALL)
    if not m:
        return {}
    try:
        data = _json.loads(m.group(1))
        return (
            data.get("props", {})
                .get("pageProps", {})
                .get("content", {})
                .get("lineup") or {}
        )
    except Exception:
        return {}


async def _get_lineups_parallel_async(
    home_candidates: list[tuple[int, str]],
    away_candidates: list[tuple[int, str]],
    home_tid: int,
    away_tid: int,
) -> tuple[dict | None, dict | None]:
    """
    Cari lineup home + away secara paralel dalam satu browser session.
    Iterasi kandidat per tim sampai dapat lineup valid.
    """
    from playwright.async_api import async_playwright

    def _extract(raw: dict, tid: int) -> dict | None:
        home_raw = raw.get("homeTeam", {})
        away_raw = raw.get("awayTeam", {})
        if str(home_raw.get("id", "")) == str(tid):
            return _parse_side(home_raw)
        if str(away_raw.get("id", "")) == str(tid):
            return _parse_side(away_raw)
        return _parse_side(home_raw) if home_raw else None

    async def _find_for_team(context, candidates, tid, label) -> dict | None:
        for mid, purl in candidates:
            raw = await _fetch_lineup_from_page(context, purl, mid)
            if not raw:
                continue
            lineup = _extract(raw, tid)
            if lineup and lineup.get("starting"):
                logger.info(f"[FotMob] {label}: {lineup['formation']} ({len(lineup['starting'])} players) — match {mid}")
                return lineup
        return None

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            user_agent=_HEADERS["User-Agent"],
            viewport={"width": 1280, "height": 720},
            locale="en-US",
        )
        # Warm-up: kunjungi homepage sekali untuk CF cookies
        page = await context.new_page()
        try:
            await page.goto("https://www.fotmob.com/", wait_until="commit", timeout=20000)
            await asyncio.sleep(1)
        except Exception:
            pass
        finally:
            await page.close()

        try:
            # Jalankan home + away paralel
            home_lineup, away_lineup = await asyncio.gather(
                _find_for_team(context, home_candidates, home_tid, "home"),
                _find_for_team(context, away_candidates, away_tid, "away"),
            )
        finally:
            await browser.close()

    return home_lineup, away_lineup


_POSITION_MAP: dict[int, str] = {
    11: "GK", 16: "GK",
    2: "RB", 3: "CB", 4: "LB", 5: "CB", 6: "CB",
    7: "RM", 8: "CM", 9: "LM", 10: "CM", 12: "CDM", 13: "CAM",
    14: "RW", 15: "LW", 17: "ST", 18: "CF",
}


def _parse_side(side: dict) -> dict:
    """
    Parse satu sisi (home/away) dari FotMob lineup.
    Structure: homeTeam.starters / homeTeam.subs (flat list).
    """
    formation = side.get("formation", "")
    starters_raw = side.get("starters", [])
    starting = []
    for p in starters_raw:
        first = p.get("firstName", "")
        last  = p.get("lastName", "")
        name  = p.get("name") or (f"{first} {last}".strip()) or "Unknown"
        pos_id = p.get("positionId") or p.get("usualPlayingPositionId") or 0
        starting.append({
            "name":      name,
            "position":  _POSITION_MAP.get(pos_id, str(pos_id)),
            "number":    p.get("shirtNumber"),
            "player_id": p.get("id"),
        })
    return {
        "formation": formation,
        "starting":  starting,
        "missing":   [],  # FotMob tidak expose injury list di sini
    }


# ─── Public API ───────────────────────────────────────────────────────────────

def get_last_lineup(home_team: str, away_team: str) -> tuple[dict | None, dict | None]:
    """
    Ambil last starting lineup dari FotMob untuk home dan away team.
    Masing-masing tim dicari match terakhirnya secara independen.
    Returns (home_lineup, away_lineup) — None jika tidak ditemukan.
    """
    home_tid = _find_team_id(home_team)
    away_tid = _find_team_id(away_team)

    if not home_tid and not away_tid:
        return None, None

    home_candidates = _get_recent_matches(home_tid) if home_tid else []
    away_candidates = _get_recent_matches(away_tid) if away_tid else []

    if not home_candidates and not away_candidates:
        logger.warning(f"[FotMob] Tidak ada kandidat match untuk {home_team} / {away_team}")
        return None, None

    home_lineup, away_lineup = asyncio.run(
        _get_lineups_parallel_async(home_candidates, away_candidates, home_tid or 0, away_tid or 0)
    )
    return home_lineup, away_lineup
