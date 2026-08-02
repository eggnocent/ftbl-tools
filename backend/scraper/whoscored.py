"""
WhoScored scraper — Eksperimen Playwright Firefox + network interception.

Strategi:
1. Buka homepage WhoScored untuk warm-up cookies
2. Navigasi ke halaman statistik tim
3. Intercept semua JSON responses dari api.whoscored.com atau XHR internal
4. Klik tab Defensive/Offensive/Passing untuk trigger lebih banyak data
5. Fallback: coba extract JS global variables
6. Parse hasil ke format PlayerStats

Jika gagal (captured_json kosong / parser return []) → caller harus fallback ke Sofascore.
"""

import asyncio
import logging
import re

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko/20100101 Firefox/120.0"
)

# ─── Team ID mapping (WhoScored internal IDs) ─────────────────────────────────

# Format: "Team Name": (id, "country-team-slug")
# Slug diambil dari URL WhoScored: /teams/{id}/show/{slug}
WHOSCORED_TEAMS: dict[str, tuple[int, str]] = {
    # Premier League
    "Arsenal":                           (    13,  "england-arsenal"),
    "Aston Villa":                       (    24,  "england-aston-villa"),
    "Bournemouth":                       (   183,  "england-bournemouth"),
    "Brentford":                         (   189,  "england-brentford"),
    "Brighton":                          (   211,  "england-brighton"),
    "Burnley":                           (   184,  "england-burnley"),
    "Chelsea":                           (    15,  "england-chelsea"),
    "Crystal Palace":                    (   162,  "england-crystal-palace"),
    "Everton":                           (    31,  "england-everton"),
    "Fulham":                            (   170,  "england-fulham"),
    "Leeds":                             (    19,  "england-leeds"),
    "Liverpool":                         (    26,  "england-liverpool"),
    "Manchester City":                   (   167,  "england-manchester-city"),
    "Manchester United":                 (    32,  "england-manchester-united"),
    "Newcastle":                         (    23,  "england-newcastle"),
    "Nottingham Forest":                 (   174,  "england-nottingham-forest"),
    "Sunderland":                        (    16,  "england-sunderland"),
    "Tottenham":                         (    30,  "england-tottenham"),
    "West Ham":                          (    29,  "england-west-ham"),
    "Wolves":                            (   161,  "england-wolves"),
    # Championship
    "Birmingham":                        (   157,  "england-birmingham"),
    "Blackburn":                         (   158,  "england-blackburn"),
    "Bristol City":                      (   182,  "england-bristol-city"),
    "Charlton":                          (   160,  "england-charlton"),
    "Coventry":                          (    17,  "england-coventry"),
    "Derby":                             (    20,  "england-derby"),
    "Hull":                              (   214,  "england-hull"),
    "Ipswich":                           (   165,  "england-ipswich"),
    "Leicester":                         (    14,  "england-leicester"),
    "Middlesbrough":                     (    21,  "england-middlesbrough"),
    "Millwall":                          (   192,  "england-millwall"),
    "Norwich":                           (   168,  "england-norwich"),
    "Oxford":                            (   197,  "england-oxford"),
    "Portsmouth":                        (   169,  "england-portsmouth"),
    "Preston":                           (   181,  "england-preston"),
    "Queens Park Rangers":               (   171,  "england-queens-park-rangers"),
    "Sheffield United":                  (   163,  "england-sheffield-united"),
    "Sheffield Wednesday":               (    25,  "england-sheffield-wednesday"),
    "Southampton":                       (    18,  "england-southampton"),
    "Stoke":                             (    96,  "england-stoke"),
    "Swansea":                           (   259,  "england-swansea"),
    "Watford":                           (    27,  "england-watford"),
    "West Bromwich Albion":              (   175,  "england-west-bromwich-albion"),
    "Wrexham":                           (   199,  "england-wrexham"),
    # League One
    "AFC Wimbledon":                     (  5955,  "england-afc-wimbledon"),
    "Barnsley":                          (   142,  "england-barnsley"),
    "Blackpool":                         (    93,  "england-blackpool"),
    "Bolton":                            (    92,  "england-bolton"),
    "Bradford":                          (    22,  "england-bradford"),
    "Burton":                            (  1786,  "england-burton"),
    "Cardiff":                           (   188,  "england-cardiff"),
    "Doncaster":                         (   910,  "england-doncaster"),
    "Exeter":                            (    98,  "england-exeter"),
    "Huddersfield":                      (   166,  "england-huddersfield"),
    "Leyton Orient":                     (    97,  "england-leyton-orient"),
    "Lincoln City":                      (   203,  "england-lincoln-city"),
    "Luton":                             (    95,  "england-luton"),
    "Mansfield":                         (    99,  "england-mansfield"),
    "Northampton":                       (   316,  "england-northampton"),
    "Peterborough":                      (   215,  "england-peterborough"),
    "Plymouth":                          (   212,  "england-plymouth"),
    "Port Vale":                         (    91,  "england-port-vale"),
    "Reading":                           (    94,  "england-reading"),
    "Rotherham":                         (   210,  "england-rotherham"),
    "Stevenage":                         (   990,  "england-stevenage"),
    "Stockport County":                  (   172,  "england-stockport-county"),
    "Wigan":                             (   194,  "england-wigan"),
    "Wycombe":                           (   196,  "england-wycombe"),
    # League Two
    "Accrington":                        (  2157,  "england-accrington"),
    "Barnet":                            (   206,  "england-barnet"),
    "Barrow":                            (  1383,  "england-barrow"),
    "Bristol Rovers":                    (   185,  "england-bristol-rovers"),
    "Bromley":                           (  3940,  "england-bromley"),
    "Cambridge U":                       (   193,  "england-cambridge-u"),
    "Cheltenham":                        (   258,  "england-cheltenham"),
    "Chesterfield":                      (   180,  "england-chesterfield"),
    "Colchester":                        (   195,  "england-colchester"),
    "Crawley":                           (  1994,  "england-crawley"),
    "Crewe":                             (   176,  "england-crewe"),
    "Fleetwood":                         (  3936,  "england-fleetwood"),
    "Gillingham":                        (   191,  "england-gillingham"),
    "Grimsby":                           (   164,  "england-grimsby"),
    "Harrogate Town":                    (  1974,  "england-harrogate-town"),
    "Milton Keynes Dons":                (    28,  "england-milton-keynes-dons"),
    "Newport":                           (  1394,  "england-newport"),
    "Notts Co.":                         (   198,  "england-notts-co-"),
    "Oldham":                            (   190,  "england-oldham"),
    "Salford City":                      ( 10616,  "england-salford-city"),
    "Shrewsbury":                        (   207,  "england-shrewsbury"),
    "Swindon":                           (   159,  "england-swindon"),
    "Tranmere":                          (   141,  "england-tranmere"),
    "Walsall":                           (   173,  "england-walsall"),
    # La Liga
    "Athletic Club":                     (    53,  "spain-athletic-club"),
    "Atletico Madrid":                   (    63,  "spain-atletico-madrid"),
    "Barcelona":                         (    65,  "spain-barcelona"),
    "Celta Vigo":                        (    62,  "spain-celta-vigo"),
    "Deportivo Alaves":                  (    60,  "spain-deportivo-alaves"),
    "Elche":                             (   833,  "spain-elche"),
    "Espanyol":                          (    70,  "spain-espanyol"),
    "Getafe":                            (   819,  "spain-getafe"),
    "Girona":                            (  2783,  "spain-girona"),
    "Levante":                           (   832,  "spain-levante"),
    "Mallorca":                          (    51,  "spain-mallorca"),
    "Osasuna":                           (   131,  "spain-osasuna"),
    "Rayo Vallecano":                    (    64,  "spain-rayo-vallecano"),
    "Real Betis":                        (    54,  "spain-real-betis"),
    "Real Madrid":                       (    52,  "spain-real-madrid"),
    "Real Oviedo":                       (    61,  "spain-real-oviedo"),
    "Real Sociedad":                     (    68,  "spain-real-sociedad"),
    "Sevilla":                           (    67,  "spain-sevilla"),
    "Valencia":                          (    55,  "spain-valencia"),
    "Villarreal":                        (   839,  "spain-villarreal"),
    # Bundesliga
    "Augsburg":                          (  1730,  "germany-augsburg"),
    "Bayer Leverkusen":                  (    36,  "germany-bayer-leverkusen"),
    "Bayern Munich":                     (    37,  "germany-bayern-munich"),
    "Borussia Dortmund":                 (    44,  "germany-borussia-dortmund"),
    "Borussia M.Gladbach":               (   134,  "germany-borussia-m-gladbach"),
    "Eintracht Frankfurt":               (    45,  "germany-eintracht-frankfurt"),
    "FC Heidenheim":                     (  4852,  "germany-fc-heidenheim"),
    "FC Koln":                           (   282,  "germany-fc-koln"),
    "Freiburg":                          (    50,  "germany-freiburg"),
    "Hamburger SV":                      (    38,  "germany-hamburger-sv"),
    "Hoffenheim":                        (  1211,  "germany-hoffenheim"),
    "Mainz 05":                          (   219,  "germany-mainz-05"),
    "RB Leipzig":                        (  7614,  "germany-rb-leipzig"),
    "St. Pauli":                         (   283,  "germany-st-pauli"),
    "Union Berlin":                      (   796,  "germany-union-berlin"),
    "VfB Stuttgart":                     (    41,  "germany-vfb-stuttgart"),
    "Werder Bremen":                     (    42,  "germany-werder-bremen"),
    "Wolfsburg":                         (    33,  "germany-wolfsburg"),
    # Serie A
    "AC Milan":                          (    80,  "italy-ac-milan"),
    "Atalanta":                          (   300,  "italy-atalanta"),
    "Bologna":                           (    71,  "italy-bologna"),
    "Cagliari":                          (    78,  "italy-cagliari"),
    "Como":                              (  1290,  "italy-como"),
    "Cremonese":                         (  2731,  "italy-cremonese"),
    "Fiorentina":                        (    73,  "italy-fiorentina"),
    "Padova":                            ( 19397,  "italy-calcio-padova"),
    "Venezia":                           (    85,  "italy-venezia"),
    "Genoa":                             (   278,  "italy-genoa"),
    "Inter":                             (    75,  "italy-inter"),
    "Juventus":                          (    87,  "italy-juventus"),
    "Lazio":                             (    77,  "italy-lazio"),
    "Lecce":                             (    79,  "italy-lecce"),
    "Napoli":                            (   276,  "italy-napoli"),
    "Parma Calcio 1913":                 ( 24341,  "italy-parma-calcio-1913"),
    "Pisa":                              (   777,  "italy-pisa"),
    "Roma":                              (    84,  "italy-roma"),
    "Sassuolo":                          (  2889,  "italy-sassuolo"),
    "Torino":                            (    72,  "italy-torino"),
    "Udinese":                           (    86,  "italy-udinese"),
    "Verona":                            (    76,  "italy-verona"),
    # Ligue 1
    "Angers":                            (   614,  "france-angers"),
    "Auxerre":                           (   308,  "france-auxerre"),
    "Brest":                             (  2332,  "france-brest"),
    "Le Havre":                          (   217,  "france-le-havre"),
    "Lens":                              (   309,  "france-lens"),
    "Lille":                             (   607,  "france-lille"),
    "Lorient":                           (   146,  "france-lorient"),
    "Lyon":                              (   228,  "france-lyon"),
    "Marseille":                         (   249,  "france-marseille"),
    "Metz":                              (   314,  "france-metz"),
    "Monaco":                            (   248,  "france-monaco"),
    "Nantes":                            (   302,  "france-nantes"),
    "Nice":                              (   613,  "france-nice"),
    "Paris FC":                          (  2832,  "france-paris-fc"),
    "Paris Saint-Germain":               (   304,  "france-paris-saint-germain"),
    "Rennes":                            (   313,  "france-rennes"),
    "Strasbourg":                        (   148,  "france-strasbourg"),
    "Toulouse":                          (   246,  "france-toulouse"),
    # Eredivisie
    "AZ Alkmaar":                        (   243,  "netherlands-az-alkmaar"),
    "Ajax":                              (   130,  "netherlands-ajax"),
    "Almere City":                       (  1347,  "netherlands-almere-city-fc"),
    "Excelsior":                         (   867,  "netherlands-excelsior"),
    "FC Groningen":                      (   758,  "netherlands-fc-groningen"),
    "FC Utrecht":                        (   128,  "netherlands-fc-utrecht"),
    "FC Volendam":                       (   762,  "netherlands-fc-volendam"),
    "Feyenoord":                         (   256,  "netherlands-feyenoord"),
    "Fortuna Sittard":                   (   242,  "netherlands-fortuna-sittard"),
    "Go Ahead Eagles":                   (   874,  "netherlands-go-ahead-eagles"),
    "Heracles":                          (   870,  "netherlands-heracles"),
    "NAC Breda":                         (   783,  "netherlands-nac-breda"),
    "NEC Nijmegen":                      (   116,  "netherlands-nec-nijmegen"),
    "PEC Zwolle":                        (   868,  "netherlands-pec-zwolle"),
    "PSV Eindhoven":                     (   129,  "netherlands-psv-eindhoven"),
    "SC Heerenveen":                     (   287,  "netherlands-sc-heerenveen"),
    "RKC Waalwijk":                      (   114,  "netherlands-rkc-waalwijk"),
    "Sparta Rotterdam":                  (   303,  "netherlands-sparta-rotterdam"),
    "Telstar":                           (   876,  "netherlands-telstar"),
    "Twente":                            (   113,  "netherlands-twente"),
    # Süper Lig
    "Alanyaspor":                        (  3473,  "turkey-alanyaspor"),
    "Antalyaspor":                       (   227,  "turkey-antalyaspor"),
    "Besiktas":                          (   133,  "turkey-besiktas"),
    "Eyupspor":                          (  3476,  "turkey-eyupspor"),
    "Fatih Karagumruk":                  (  2719,  "turkey-fatih-karagumruk"),
    "Fenerbahce":                        (   223,  "turkey-fenerbahce"),
    "Galatasaray":                       (   294,  "turkey-galatasaray"),
    "Gaziantep FK":                      (  2319,  "turkey-gaziantep-fk"),
    "Genclerbirligi":                    (   156,  "turkey-genclerbirligi"),
    "Goztepe":                           (   254,  "turkey-goztepe"),
    "Istanbul Basaksehir":               (  2201,  "turkey-istanbul-basaksehir"),
    "Kasimpasa":                         (  3475,  "turkey-kasimpasa"),
    "Kayserispor":                       (  2200,  "turkey-kayserispor"),
    "Kocaelispor":                       (   224,  "turkey-kocaelispor"),
    "Konyaspor":                         (  2006,  "turkey-konyaspor"),
    "Rizespor":                          (   750,  "turkey-rizespor"),
    "Samsunspor":                        (   154,  "turkey-samsunspor"),
    "Trabzonspor":                       (   226,  "turkey-trabzonspor"),
    # MLS
    "Atlanta United":                    ( 26666,  "usa-atlanta-united"),
    "Austin FC":                         ( 29664,  "usa-austin-fc"),
    "CF Montreal":                       ( 11135,  "usa-cf-montreal"),
    "Charlotte FC":                      ( 30105,  "usa-charlotte-fc"),
    "Chicago Fire FC":                   (  1118,  "usa-chicago-fire-fc"),
    "Colorado Rapids":                   (  1120,  "usa-colorado-rapids"),
    "Columbus Crew":                     (  1113,  "usa-columbus-crew"),
    "DC United":                         (  1119,  "usa-dc-united"),
    "FC Cincinnati":                     ( 24949,  "usa-fc-cincinnati"),
    "FC Dallas":                         (  2948,  "usa-fc-dallas"),
    "Houston Dynamo FC":                 (  3624,  "usa-houston-dynamo-fc"),
    "Inter Miami CF":                    ( 28925,  "usa-inter-miami-cf"),
    "LA Galaxy":                         (  1117,  "usa-la-galaxy"),
    "Los Angeles FC":                    ( 27482,  "usa-los-angeles-fc"),
    "Minnesota United":                  (  9293,  "usa-minnesota-united"),
    "Nashville SC":                      ( 27497,  "usa-nashville-sc"),
    "New England Revolution":            (  1114,  "usa-new-england-revolution"),
    "New York City FC":                  ( 19584,  "usa-new-york-city-fc"),
    "Orlando City":                      ( 10221,  "usa-orlando-city"),
    "Philadelphia Union":                (  8586,  "usa-philadelphia-union"),
    "Portland Timbers":                  ( 11133,  "usa-portland-timbers"),
    "Real Salt Lake":                    (  2947,  "usa-real-salt-lake"),
    "Red Bull New York":                 (  1121,  "usa-red-bull-new-york"),
    "San Diego FC":                      ( 32064,  "usa-san-diego-fc"),
    "San Jose Earthquakes":              (  1122,  "usa-san-jose-earthquakes"),
    "Seattle Sounders FC":               (  5973,  "usa-seattle-sounders-fc"),
    "Sporting Kansas City":              (  1116,  "usa-sporting-kansas-city"),
    "St. Louis City":                    ( 30664,  "usa-st-louis-city"),
    "Toronto FC":                        (  4186,  "usa-toronto-fc"),
    "Vancouver Whitecaps":               ( 11134,  "usa-vancouver-whitecaps"),
    # Brasileirão Série A
    "Athletico Paranaense":              (  1243,  "brazil-athletico-paranaense"),
    "Atletico MG":                       (  1235,  "brazil-atletico-mg"),
    "Bahia":                             (  1221,  "brazil-bahia"),
    "Botafogo RJ":                       (  1227,  "brazil-botafogo-rj"),
    "Chapecoense AF":                    (  8865,  "brazil-chapecoense-af"),
    "Corinthians":                       (  1237,  "brazil-corinthians"),
    "Coritiba":                          (  1236,  "brazil-coritiba"),
    "Cruzeiro":                          (  1230,  "brazil-cruzeiro"),
    "Flamengo":                          (  1239,  "brazil-flamengo"),
    "Fluminense":                        (  1232,  "brazil-fluminense"),
    "Gremio":                            (  1244,  "brazil-gremio"),
    "Internacional":                     (  1219,  "brazil-internacional"),
    "Mirassol":                          (  6332,  "brazil-mirassol"),
    "Palmeiras":                         (  1234,  "brazil-palmeiras"),
    "Red Bull Bragantino":               (  5438,  "brazil-red-bull-bragantino"),
    "Remo":                              (  4617,  "brazil-remo"),
    "Santos FC":                         (  1241,  "brazil-santos-fc"),
    "Sao Paulo":                         (  1224,  "brazil-sao-paulo"),
    "Vasco da Gama":                     (  1226,  "brazil-vasco-da-gama"),
    "Vitoria":                           (  1238,  "brazil-vitoria"),
    # Liga Profesional (Argentina)
    "Aldosivi":                          (  6145,  "argentina-aldosivi"),
    "Argentinos Juniors":                (   907,  "argentina-argentinos-juniors"),
    "Atletico Tucuman":                  (  6148,  "argentina-atletico-tucuman"),
    "Banfield":                          (  1303,  "argentina-banfield"),
    "Barracas Central":                  (  9603,  "argentina-barracas-central"),
    "Belgrano":                          (   894,  "argentina-belgrano"),
    "Boca Juniors":                      (   889,  "argentina-boca-juniors"),
    "Central Cordoba de Santiago":       (  9627,  "argentina-central-cordoba-de-santiago"),
    "Club Atletico Platense":            (  5886,  "argentina-club-atletico-platense"),
    "Defensa y Justicia":                (  6147,  "argentina-defensa-y-justicia"),
    "Deportivo Riestra":                 ( 11007,  "argentina-deportivo-riestra"),
    "Estudiantes":                       (   901,  "argentina-estudiantes"),
    "Estudiantes de Rio Cuarto":         (  9624,  "argentina-estudiantes-de-rio-cuarto"),
    "Gimnasia LP":                       (   896,  "argentina-gimnasia-lp"),
    "Gimnasia Mendoza":                  ( 17878,  "argentina-gimnasia-mendoza"),
    "Huracan":                           (   898,  "argentina-huracan"),
    "Independiente":                     (   897,  "argentina-independiente"),
    "Independiente Rivadavia":           (  6144,  "argentina-independiente-rivadavia"),
    "Instituto":                         (  2688,  "argentina-instituto"),
    "Lanus":                             (   899,  "argentina-lanus"),
    "Newell's Old Boys":                 (   902,  "argentina-newell-s-old-boys"),
    "Racing Club":                       (   890,  "argentina-racing-club"),
    "River Plate":                       (   905,  "argentina-river-plate"),
    "Rosario Central":                   (   903,  "argentina-rosario-central"),
    "San Lorenzo":                       (   906,  "argentina-san-lorenzo"),
    "Sarmiento":                         (  9151,  "argentina-sarmiento"),
    "Talleres":                          (   893,  "argentina-talleres"),
    "Tigre":                             (  4735,  "argentina-tigre"),
    "Union":                             (   892,  "argentina-union"),
    "Velez Sarsfield":                   (   895,  "argentina-velez-sarsfield"),
    # Scottish Premiership
    "Aberdeen":                          (   105,  "scotland-aberdeen"),
    "Celtic":                            (   103,  "scotland-celtic"),
    "Dundee FC":                         (   177,  "scotland-dundee-fc"),
    "Dundee United":                     (   281,  "scotland-dundee-united"),
    "Falkirk":                           (   352,  "scotland-falkirk"),
    "Hearts":                            (   318,  "scotland-hearts"),
    "Hibernian":                         (   320,  "scotland-hibernian"),
    "Kilmarnock":                        (   178,  "scotland-kilmarnock"),
    "Livingston":                        (   787,  "scotland-livingston"),
    "Motherwell":                        (   179,  "scotland-motherwell"),
    "Rangers":                           (   306,  "scotland-rangers"),
    "St. Mirren":                        (   106,  "scotland-st-mirren"),
    # Primeira Liga
    "AVS Futebol SAD":                   (  2343,  "portugal-avs-futebol-sad"),
    "Alverca":                           (   291,  "portugal-alverca"),
    "Arouca":                            (  5948,  "portugal-arouca"),
    "Benfica":                           (   299,  "portugal-benfica"),
    "Braga":                             (   288,  "portugal-braga"),
    "Casa Pia AC":                       (  9509,  "portugal-casa-pia-ac"),
    "Estoril":                           (  2188,  "portugal-estoril"),
    "Estrela da Amadora":                ( 28635,  "portugal-estrela-da-amadora"),
    "FC Porto":                          (   297,  "portugal-fc-porto"),
    "Famalicao":                         (   935,  "portugal-famalicao"),
    "Gil Vicente":                       (   290,  "portugal-gil-vicente"),
    "Moreirense":                        (   108,  "portugal-moreirense"),
    "Nacional":                          (   936,  "portugal-nacional"),
    "Rio Ave":                           (   121,  "portugal-rio-ave"),
    "Santa Clara":                       (   251,  "portugal-santa-clara"),
    "Sporting CP":                       (   296,  "portugal-sporting-cp"),
    "Tondela":                           (  8071,  "portugal-tondela"),
    "Vitoria de Guimaraes":              (   107,  "portugal-vitoria-de-guimaraes"),
    # Saudi Pro League
    "Al Ahli":                           (  2875,  "saudi-arabia-al-ahli"),
    "Al Akhdoud":                        ( 30996,  "saudi-arabia-al-akhdoud"),
    "Al Fateh FC":                       (  7537,  "saudi-arabia-al-fateh-fc"),
    "Al Hazem":                          (  4981,  "saudi-arabia-al-hazem"),
    "Al Hilal":                          (  4975,  "saudi-arabia-al-hilal"),
    "Al Ittihad":                        (  3566,  "saudi-arabia-al-ittihad"),
    "Al Khaleej":                        ( 15424,  "saudi-arabia-al-khaleej"),
    "Al Kholood":                        ( 31698,  "saudi-arabia-al-kholood"),
    "Al Najma":                          ( 32348,  "saudi-arabia-al-najma"),
    "Al Nassr FC":                       (  4980,  "saudi-arabia-al-nassr-fc"),
    "Al Qadsiah":                        (  4977,  "saudi-arabia-al-qadsiah"),
    "Al Riyadh":                         ( 24014,  "saudi-arabia-al-riyadh"),
    "Al Shabab":                         (  4979,  "saudi-arabia-al-shabab"),
    "Al-Ettifaq":                        (  5041,  "saudi-arabia-al-ettifaq"),
    "Al-Fayha":                          ( 26970,  "saudi-arabia-al-fayha"),
    "Al-Taawoun":                        (  9208,  "saudi-arabia-al-taawoun"),
    "Damac FC":                          ( 28616,  "saudi-arabia-damac-fc"),
    "Neom SC":                           ( 32301,  "saudi-arabia-neom-sc"),
    # Liga MX
    "Atlas":                             (  1447,  "mexico-atlas"),
    "Atletico de San Luis":              (  1754,  "mexico-atletico-de-san-luis"),
    "CD Guadalajara":                    (  1454,  "mexico-cd-guadalajara"),
    "CF America":                        (  1450,  "mexico-cf-america"),
    "Club Universidad Nacional":         (  1451,  "mexico-club-universidad-nacional"),
    "Cruz Azul":                         (  1443,  "mexico-cruz-azul"),
    "FC Juarez":                         ( 23404,  "mexico-fc-juarez"),
    "Leon":                              (  1457,  "mexico-leon"),
    "Mazatlan FC":                       ( 29244,  "mexico-mazatlan-fc"),
    "Monterrey":                         (  1452,  "mexico-monterrey"),
    "Necaxa":                            (  1455,  "mexico-necaxa"),
    "Pachuca":                           (  1449,  "mexico-pachuca"),
    "Puebla":                            (  1456,  "mexico-puebla"),
    "Queretaro FC":                      (  1753,  "mexico-queretaro-fc"),
    "Santos Laguna":                     (  1448,  "mexico-santos-laguna"),
    "Tigres":                            (  1445,  "mexico-tigres"),
    "Tijuana":                           (  6205,  "mexico-tijuana"),
    "Toluca":                            (  1458,  "mexico-toluca"),
    # J1 League
    "Albirex Niigata":                   (  2391,  "japan-albirex-niigata"),
    "Avispa Fukuoka":                    (  3613,  "japan-avispa-fukuoka"),
    "Cerezo Osaka":                      (  2388,  "japan-cerezo-osaka"),
    "FC Tokyo":                          (  2390,  "japan-fc-tokyo"),
    "Gamba Osaka":                       (  2395,  "japan-gamba-osaka"),
    "Hokkaido Consadole Sapporo":        (  5349,  "japan-hokkaido-consadole-sapporo"),
    "Jubilo Iwata":                      (  2392,  "japan-jubilo-iwata"),
    "Kashima Antlers":                   (  2394,  "japan-kashima-antlers"),
    "Kashiwa Reysol":                    (  2396,  "japan-kashiwa-reysol"),
    "Kawasaki Frontale":                 (  2919,  "japan-kawasaki-frontale"),
    "Kyoto Sanga FC":                    (  3614,  "japan-kyoto-sanga-fc"),
    "Machida Zelvia":                    (  8678,  "japan-machida-zelvia"),
    "Nagoya Grampus":                    (  2389,  "japan-nagoya-grampus"),
    "Sagan Tosu":                        (  6358,  "japan-sagan-tosu"),
    "Sanfrecce Hiroshima":               (  2398,  "japan-sanfrecce-hiroshima"),
    "Shonan Bellmare":                   (  5841,  "japan-shonan-bellmare"),
    "Tokyo Verdy":                       (  2393,  "japan-tokyo-verdy"),
    "Urawa Red Diamonds":                (  2403,  "japan-urawa-red-diamonds"),
    "Vissel Kobe":                       (  2400,  "japan-vissel-kobe"),
    "Yokohama F.Marinos":                (  2402,  "japan-yokohama-f-marinos"),
    # J2 League (Japan)
    "Azul Claro Numazu":                 ( 20160,  "japan-azul-claro-numazu"),
    "Blaublitz Akita":                   (  8685,  "japan-blaublitz-akita"),
    "Ehime FC":                          (  6355,  "japan-ehime-fc"),
    "Fagiano Okayama":                   (  6354,  "japan-fagiano-okayama-fc"),
    "FC Gifu":                           (  6351,  "japan-fc-gifu"),
    "Gainare Tottori":                   (  8681,  "japan-gainare-tottori"),
    "Giravanz Kitakyushu":               (  8674,  "japan-giravanz-kitakyushu"),
    "JEF United Ichihara-Chiba":         (  2401,  "japan-jef-united-chiba"),
    "Kataller Toyama":                   (  6348,  "japan-kataller-toyama"),
    "Mito HollyHock":                    (  6356,  "japan-mito-hollyhock"),
    "Montedio Yamagata":                 (  6347,  "japan-montedio-yamagata"),
    "Omiya Ardija":                      (  2913,  "japan-rb-omiya-ardija"),
    "Renofa Yamaguchi":                  ( 20193,  "japan-renofa-yamaguchi"),
    "Roasso Kumamoto":                   (  6352,  "japan-roasso-kumamoto"),
    "Shimizu S-Pulse":                   (  2399,  "japan-shimizu-s-pulse"),
    "Thespakusatsu Gunma":               (  6353,  "japan-thespakusatsu-gunma"),
    "Tokushima Vortis":                  (  6349,  "japan-tokushima-vortis"),
    "V-Varen Nagasaki":                  (  8687,  "japan-v-varen-nagasaki"),
    "Ventforet Kofu":                    (  3612,  "japan-ventforet-kofu"),
    "Zweigen Kanazawa":                  (  8680,  "japan-zweigen-kanazawa"),
    # K League 1
    "Daegu FC":                          (  7329,  "south-korea-daegu-fc"),
    "Daejeon Hana Citizen":              (  7325,  "south-korea-daejeon-hana-citizen"),
    "FC Anyang":                         ( 13109,  "south-korea-fc-anyang"),
    "FC Seoul":                          (  4665,  "south-korea-fc-seoul"),
    "Gangwon FC":                        (  7331,  "south-korea-gangwon-fc"),
    "Gimcheon Sangmu":                   (  7330,  "south-korea-gimcheon-sangmu"),
    "Gwangju FC":                        ( 10040,  "south-korea-gwangju-fc"),
    "Jeju SK":                           (  7326,  "south-korea-jeju-sk"),
    "Jeonbuk Hyundai Motors FC":         (  3952,  "south-korea-jeonbuk-hyundai-motors-fc"),
    "Pohang Steelers":                   (  5357,  "south-korea-pohang-steelers"),
    "Suwon FC":                          (  7963,  "south-korea-suwon-fc"),
    "Ulsan HD FC":                       (  6327,  "south-korea-ulsan-hd-fc"),
    # Chinese Super League
    "Beijing Guoan":                     (  2540,  "china-beijing-guoan"),
    "Cangzhou Mighty Lions F.C.":        ( 11145,  "china-cangzhou-mighty-lions-f-c-"),
    "Changchun Yatai":                   (  3618,  "china-changchun-yatai"),
    "Chengdu Rongcheng FC":              ( 25015,  "china-chengdu-rongcheng-fc"),
    "Henan FC":                          (  4152,  "china-henan-fc"),
    "Meizhou Hakka":                     ( 24989,  "china-meizhou-hakka"),
    "Nantong Zhiyun FC":                 ( 26835,  "china-nantong-zhiyun-fc"),
    "Qingdao Hainiu":                    (  2536,  "china-qingdao-hainiu"),
    "Qingdao West Coast":                ( 29837,  "china-qingdao-west-coast"),
    "Shandong Taishan":                  (  2531,  "china-shandong-taishan"),
    "Shanghai Port":                     (  9081,  "china-shanghai-port"),
    "Shanghai Shenhua":                  (  2530,  "china-shanghai-shenhua"),
    "Shenzhen Peng City":                ( 27614,  "china-shenzhen-peng-city"),
    "Tianjin Jinmen Tiger":              (  2532,  "china-tianjin-jinmen-tiger"),
    "Wuhan Three Towns":                 ( 28340,  "china-wuhan-three-towns"),
    "Zhejiang Professional":             (  4089,  "china-zhejiang-professional"),
    # A-League Men
    "Adelaide United":                   (  3452,  "australia-adelaide-united"),
    "Auckland FC":                       ( 31731,  "australia-auckland-fc"),
    "Brisbane Roar FC":                  (  2863,  "australia-brisbane-roar-fc"),
    "Central Coast Mariners":            (  2862,  "australia-central-coast-mariners"),
    "Macarthur FC":                      ( 29543,  "australia-macarthur-fc"),
    "Melbourne City FC":                 (  9152,  "australia-melbourne-city-fc"),
    "Melbourne Victory":                 (  2876,  "australia-melbourne-victory"),
    "Newcastle Jets":                    (  3451,  "australia-newcastle-jets"),
    "Perth Glory":                       (  3453,  "australia-perth-glory"),
    "Sydney FC":                         (  3460,  "australia-sydney-fc"),
    "Wellington Phoenix":                (  4985,  "australia-wellington-phoenix"),
    "Western Sydney Wanderers FC":       ( 11607,  "australia-western-sydney-wanderers-fc"),
    # Eliteserien (Norway)
    "Bodø/Glimt":                        (   439,  "norway-bodoe-glimt"),
    # Aliases — ESPN display names / alternate spellings
    "Bodo/Glimt":                        (   439,  "norway-bodoe-glimt"),
    "AFC Bournemouth":                   (   183,  "england-bournemouth"),
    "Accrington Stanley":                (  2157,  "england-accrington"),
    "Atlético de Madrid":                (    63,  "spain-atletico-madrid"),
    "Barrow AFC":                        (  1383,  "england-barrow"),
    "Birmingham City":                   (   157,  "england-birmingham"),
    "Blackburn Rovers":                  (   158,  "england-blackburn"),
    "Bolton Wanderers":                  (    92,  "england-bolton"),
    "Bradford City":                     (    22,  "england-bradford"),
    "Brighton & Hove Albion":            (   211,  "england-brighton"),
    "Burton Albion":                     (  1786,  "england-burton"),
    "Cambridge United":                  (   193,  "england-cambridge-u"),
    "Cardiff City":                      (   188,  "england-cardiff"),
    "Charlton Athletic":                 (   160,  "england-charlton"),
    "Cheltenham Town":                   (   258,  "england-cheltenham"),
    "Colchester United":                 (   195,  "england-colchester"),
    "Coventry City":                     (    17,  "england-coventry"),
    "Crawley Town":                      (  1994,  "england-crawley"),
    "Crewe Alexandra":                   (   176,  "england-crewe"),
    "Derby County":                      (    20,  "england-derby"),
    "Doncaster Rovers":                  (   910,  "england-doncaster"),
    "Exeter City":                       (    98,  "england-exeter"),
    "Fleetwood Town":                    (  3936,  "england-fleetwood"),
    "Grimsby Town":                      (   164,  "england-grimsby"),
    "Huddersfield Town":                 (   166,  "england-huddersfield"),
    "Hull City":                         (   214,  "england-hull"),
    "Inter Milan":                       (    75,  "italy-inter"),
    "Ipswich Town":                      (   165,  "england-ipswich"),
    "Leeds United":                      (    19,  "england-leeds"),
    "Leicester City":                    (    14,  "england-leicester"),
    "Luton Town":                        (    95,  "england-luton"),
    "Mansfield Town":                    (    99,  "england-mansfield"),
    "Newcastle United":                  (    23,  "england-newcastle"),
    "Newport County":                    (  1394,  "england-newport"),
    "Northampton Town":                  (   316,  "england-northampton"),
    "Norwich City":                      (   168,  "england-norwich"),
    "Notts County":                      (   198,  "england-notts-co-"),
    "Oldham Athletic":                   (   190,  "england-oldham"),
    "Oxford United":                     (   197,  "england-oxford"),
    "PSG":                               (   304,  "france-paris-saint-germain"),
    "Peterborough United":               (   215,  "england-peterborough"),
    "Plymouth Argyle":                   (   212,  "england-plymouth"),
    "Preston North End":                 (   181,  "england-preston"),
    "Rotherham United":                  (   210,  "england-rotherham"),
    "Shrewsbury Town":                   (   207,  "england-shrewsbury"),
    "Stoke City":                        (    96,  "england-stoke"),
    "Swansea City":                      (   259,  "england-swansea"),
    "Swindon Town":                      (   159,  "england-swindon"),
    "Tottenham Hotspur":                 (    30,  "england-tottenham"),
    "Tranmere Rovers":                   (   141,  "england-tranmere"),
    "West Brom":                         (   175,  "england-west-bromwich-albion"),
    "West Ham United":                   (    29,  "england-west-ham"),
    "Wigan Athletic":                    (   194,  "england-wigan"),
    "Wolverhampton":                     (   161,  "england-wolves"),
    "Wolverhampton Wanderers":           (   161,  "england-wolves"),
    "Wycombe Wanderers":                 (   196,  "england-wycombe"),

    # ── Serie B (Italy) ──  (Padova/Venezia already mapped above → not repeated)
    "Bari":                       (   74, "italy-bari"),
    "Carrarese":                  ( 1499, "italy-carrarese"),
    "Catanzaro":                  ( 2213, "italy-catanzaro"),
    "Cesena":                     (19415, "italy-cesena"),
    "Empoli":                     (  272, "italy-empoli"),
    "Frosinone":                  ( 2732, "italy-frosinone"),
    "Juve Stabia":                ( 2891, "italy-juve-stabia"),
    "Mantova":                    ( 2733, "italy-mantova"),
    "Modena":                     ( 1287, "italy-modena"),
    "Monza":                      (  269, "italy-monza"),
    "Palermo":                    ( 1285, "italy-palermo"),
    "Pescara":                    (  277, "italy-pescara"),
    "Reggiana":                   ( 1498, "italy-ac-reggiana-1919"),
    "Sampdoria":                  (  271, "italy-sampdoria"),
    "Spezia":                     ( 1501, "italy-spezia"),
    "Sudtirol":                   ( 8182, "italy-sudtirol"),
    "Suditrol":                   ( 8182, "italy-sudtirol"),         # alias: ESPN/DB typo
    "US Avellino":                (  780, "italy-avellino"),
    "Virtus Entella":             ( 9361, "italy-virtus-entella"),

    # ── 2. Bundesliga (Germany) ──
    "1. FC Magdeburg":            (  808, "germany-magdeburg"),
    "1. FC Nürnberg":             (  137, "germany-nuernberg"),
    "Arminia Bielefeld":          (   40, "germany-arminia-bielefeld"),
    "Dynamo Dresden":             ( 1731, "germany-dynamo-dresden"),
    "Fortuna Düsseldorf":         ( 1150, "germany-fortuna-duesseldorf"),
    "Hannover 96":                (  110, "germany-hannover-96"),
    "Hertha Berlin":              (   47, "germany-hertha-berlin"),
    "Holstein Kiel":              ( 1206, "germany-holstein-kiel"),
    "Kaiserslautern":             (   43, "germany-kaiserslautern"),
    "Karlsruher SC":              (  112, "germany-karlsruher-sc"),
    "Preußen Münster":            ( 1157, "germany-preussen-muenster"),
    "SC Paderborn 07":            (  810, "germany-paderborn"),
    "SV 07 Elversberg":           ( 1134, "germany-elversberg"),
    "SV Darmstadt 98":            ( 1147, "germany-darmstadt"),
    "Schalke 04":                 (   39, "germany-schalke-04"),
    "SpVgg Greuther Fürth":       (   89, "germany-greuther-fuerth"),
    "TSV Eintracht Braunschweig": ( 1138, "germany-eintracht-braunschweig"),
    "VfL Bochum":                 (  109, "germany-bochum"),

    # ── La Liga 2 / Segunda (Spain) ──
    "Albacete":                   (  821, "spain-albacete"),
    "Almería":                    ( 1799, "spain-almeria"),
    "Burgos":                     ( 1313, "spain-burgos-cf"),
    "Castellón":                  ( 2268, "spain-castellon"),
    "Ceuta":                      (11917, "spain-ad-ceuta-fc"),
    "Cultural Leonesa":           ( 1351, "spain-cultural-leonesa"),
    "Cádiz":                      ( 1354, "spain-cadiz"),
    "Córdoba":                    (  820, "spain-cordoba"),
    "Deportivo La Coruña":        (   59, "spain-deportivo-de-a-coruna"),
    "Eibar":                      (  824, "spain-eibar"),
    "FC Andorra":                 (28647, "andorra-fc-andorra"),
    "Granada":                    (  925, "spain-granada"),
    "Huesca":                     ( 5006, "spain-sd-huesca"),
    "Las Palmas":                 (  838, "spain-las-palmas"),
    "Leganés":                    (  825, "spain-leganes"),
    "Mirandés":                   ( 2257, "spain-cd-mirandes"),
    "Málaga":                     (   69, "spain-malaga"),
    "Racing Santander":           (   56, "spain-racing-santander"),
    "Real Sociedad II":           ( 6151, "spain-real-sociedad-b"),
    "Real Valladolid":            (   58, "spain-real-valladolid"),
    "Real Zaragoza":              (   66, "spain-real-zaragoza"),
    "Sporting Gijón":             (  830, "spain-sporting-gijon"),

    # ── 3. Liga (Germany) ──  (no ESPN names in DB yet; keys from WhoScored, verify vs ESPN when scraped)
    "1860 Munich":                (   34, "germany-1860-munich"),
    "MSV Duisburg":               (   35, "germany-msv-duisburg"),
    "Hansa Rostock":              (   48, "germany-hansa-rostock"),
    "SSV Ulm":                    (   49, "germany-ulm"),
    "Alemannia Aachen":           (   90, "germany-alemannia-aachen"),
    "Waldhof Mannheim":           (  136, "germany-waldhof-mannheim"),
    "Energie Cottbus":            (  286, "germany-energie-cottbus"),
    "Saarbrücken":                (  746, "germany-saarbruecken"),
    "Saarbrucken":                (  746, "germany-saarbruecken"),   # alias ASCII
    "Osnabrück":                  (  757, "germany-osnabrueck"),
    "Osnabruck":                  (  757, "germany-osnabrueck"),     # alias ASCII
    "Wehen Wiesbaden":            (  800, "germany-wehen-wiesbaden"),
    "VfB Stuttgart II":           (  805, "germany-vfb-stuttgart-ii"),
    "Erzgebirge Aue":             (  813, "germany-erzgebirge-aue"),
    "Schweinfurt 05":             ( 1136, "germany-fc-schweinfurt"),
    "Jahn Regensburg":            ( 1143, "germany-jahn-regensburg"),
    "Rot-Weiss Essen":            ( 1145, "germany-rw-essen"),
    "RW Essen":                   ( 1145, "germany-rw-essen"),       # alias ASCII
    "SC Verl":                    ( 1158, "germany-sc-verl"),
    "Ingolstadt":                 ( 3429, "germany-ingolstadt"),
    "TSV Havelse":                ( 4741, "germany-tsv-havelse"),
    "Hoffenheim II":              ( 4824, "germany-hoffenheim-ii"),
    "Viktoria Köln":              (10353, "germany-viktoria-koln-1904"),
    "Viktoria Koln":              (10353, "germany-viktoria-koln-1904"),  # alias ASCII

    # ── National Teams (World Cup 2026) ───────────────────────────────────────
    # Europe
    "England":                  (  345, "england-england"),
    "Germany":                  (  336, "germany-germany"),
    "France":                   (  341, "france-france"),
    "Spain":                    (  338, "spain-spain"),
    "Portugal":                 (  340, "portugal-portugal"),
    "Netherlands":              (  335, "netherlands-netherlands"),
    "Belgium":                  (  339, "belgium-belgium"),
    "Croatia":                  (  337, "croatia-croatia"),
    "Austria":                  (  324, "austria-austria"),
    "Scotland":                 (  424, "scotland-scotland"),
    "Norway":                   (  334, "norway-norway"),
    "Switzerland":              (  423, "switzerland-switzerland"),
    "Romania":                  (  412, "international-romania"),
    # UEFA WC Qualifiers
    "Italy":                    (  343, "international-italy"),
    "Denmark":                  (  425, "international-denmark"),
    "Poland":                   (  342, "international-poland"),
    "Sweden":                   (  344, "international-sweden"),
    "Ukraine":                  (  462, "international-ukraine"),
    "Wales":                    (  421, "international-wales"),
    "Czechia":                  (  332, "international-czechia"),
    "Czech Republic":           (  332, "international-czechia"),
    "Slovakia":                 (  484, "international-slovakia"),
    "Albania":                  (  814, "international-albania"),
    "Northern Ireland":         (  330, "international-northern-ireland"),
    "North Macedonia":          (  827, "international-north-macedonia"),
    "Kosovo":                   (15171, "international-kosovo"),
    "Bosnia and Herzegovina":   (  768, "international-bosnia-and-herzegovina"),
    "Bosnia & Herzegovina":     (  768, "international-bosnia-and-herzegovina"),
    "Republic of Ireland":      (  331, "international-ireland"),
    "Ireland":                  (  331, "international-ireland"),
    # South America
    "Brazil":           (  409, "brazil-brazil"),
    "Argentina":        (  346, "argentina-argentina"),
    "Colombia":         (  408, "colombia-colombia"),
    "Uruguay":          (  967, "uruguay-uruguay"),
    "Ecuador":          (  419, "ecuador-ecuador"),
    "Paraguay":         (  417, "paraguay-paraguay"),
    # CONCACAF
    "Mexico":           (  972, "mexico-mexico"),
    "United States":    (  968, "usa-usa"),
    "Canada":           ( 1160, "canada-canada"),
    "Panama":           ( 2694, "panama-panama"),
    # Africa
    "Morocco":          (  495, "morocco-morocco"),
    "South Africa":     (  485, "south-africa-south-africa"),
    "Senegal":          (  957, "senegal-senegal"),
    "Egypt":            (  944, "egypt-egypt"),
    "Ghana":            (  965, "ghana-ghana"),
    "Tunisia":          (  959, "tunisia-tunisia"),
    "Algeria":          (  966, "algeria-algeria"),
    "Cape Verde":       ( 2555, "cape-verde-cape-verde"),
    "Ivory Coast":      (  973, "ivory-coast-ivory-coast"),
    # Asia
    "Japan":            (  986, "japan-japan"),
    "South Korea":      ( 1159, "south-korea-south-korea"),
    "Australia":        (  328, "australia-australia"),
    "New Zealand":      ( 1918, "new-zealand-new-zealand"),
    "Saudi Arabia":     (  494, "saudi-arabia-saudi-arabia"),
    "Qatar":            ( 2379, "qatar-qatar"),
    "Uzbekistan":       ( 1563, "uzbekistan-uzbekistan"),
    "Jordan":           ( 1489, "jordan-jordan"),
    # Türkiye — slug resmi WhoScored
    "Turkey":           (  333, "international-turkiye"),
    "Türkiye":          (  333, "international-turkiye"),
}

# Backward compat: dict of id only (used by routes)
WHOSCORED_TEAM_IDS: dict[str, int] = {k: v[0] for k, v in WHOSCORED_TEAMS.items()}


# ── Tournament (league-level) mapping ──────────────────────────────────────────
# Nama liga (= nama ESPN di LEAGUES) → path tournament WhoScored.
# Dipakai endpoint scrape per-liga: roster di-discover live dari halaman tournament
# (stage reguler, bukan playoff), lalu tiap tim di-scrape dalam SATU sesi browser.
# Verified live 2026-06-28. Cup TIDAK di sini (roster tak tetap → scrape per-tim/match).
WHOSCORED_TOURNAMENTS: dict[str, str] = {
    # England (region 252)
    "Premier League": "/regions/252/tournaments/2/england-premier-league",
    "Championship":   "/regions/252/tournaments/7/england-championship",
    "League One":     "/regions/252/tournaments/8/england-league-one",
    "League Two":     "/regions/252/tournaments/9/england-league-two",
    # Spain (region 206)
    "La Liga":        "/regions/206/tournaments/4/spain-laliga",
    "La Liga 2":      "/regions/206/tournaments/63/spain-segunda-división",
    # Italy (region 108)
    "Serie A":        "/regions/108/tournaments/5/italy-serie-a",
    "Serie B":        "/regions/108/tournaments/19/italy-serie-b",
    # Germany (region 81)
    "Bundesliga":     "/regions/81/tournaments/3/germany-bundesliga",
    "2. Bundesliga":  "/regions/81/tournaments/6/germany-2-bundesliga",
    "3. Liga":        "/regions/81/tournaments/308/germany-3-liga",
    # France (region 74)
    "Ligue 1":        "/regions/74/tournaments/22/france-ligue-1",
    "Ligue 2":        "/regions/74/tournaments/37/france-ligue-2",
    # Belgium / Greece
    "Pro League":     "/regions/22/tournaments/18/belgium-jupiler-pro-league",
    "Super League":   "/regions/84/tournaments/65/greece-super-league",
    # Austria
    "Austrian Bundesliga": "/regions/15/tournaments/32/austria-bundesliga",
    # Tier A Domestics - Additional
    "Eredivisie":              "/regions/224/tournaments/21/netherlands-eredivisie",
    "Brasileirão Série A":     "/regions/7/tournaments/15/brazil-serie-a",
    "Primeira Liga":           "/regions/167/tournaments/32/portugal-primeira-liga",
    "Scottish Premiership":    "/regions/255/tournaments/59/scotland-premier-league",
    "Süper Lig":               "/regions/243/tournaments/34/turkey-super-lig",
    "Russian Premier League":  "/regions/185/tournaments/30/russia-premier-league",
    "MLS":                     "/regions/267/tournaments/136/usa-mls",
    # International - Major Tournaments
    "FIFA World Cup":          "/regions/1/tournaments/10/world-fifa-world-cup",
    "UEFA Nations League":     "/regions/0/tournaments/745/international-uefa-nations-league",
    "Africa Cup of Nations":   "/regions/1/tournaments/62/international-africa-cup-of-nations",
    "AFC Asian Cup":           "/regions/1/tournaments/46/international-afc-asian-cup",
    "Copa America":            "/regions/1/tournaments/47/international-copa-america",
    "CONCACAF Nations League": "/regions/1/tournaments/748/international-concacaf-nations-league",
    "FIFA Friendlies":         "/regions/1/tournaments/12/international-friendly",
    # WC Qualifiers
    "UEFA WC Qualifiers":      "/regions/0/tournaments/40/international-uefa-world-cup-qualification",
    "CONMEBOL WC Qualifiers":  "/regions/1/tournaments/49/international-conmebol-wc-qualification",
    "AFC WC Qualifiers":       "/regions/1/tournaments/45/international-afc-wc-qualification",
    "CAF WC Qualifiers":       "/regions/1/tournaments/50/international-caf-wc-qualification",
    "CONCACAF WC Qualifiers":  "/regions/1/tournaments/48/international-concacaf-wc-qualification",
}


def get_team_info(team_name: str) -> tuple[int, str] | None:
    """Lookup WhoScored (id, slug). Exact match dulu, lalu fuzzy dengan ratio check."""
    if team_name in WHOSCORED_TEAMS:
        return WHOSCORED_TEAMS[team_name]
    tl = team_name.lower()
    for k, v in WHOSCORED_TEAMS.items():
        kl = k.lower()
        if tl in kl or kl in tl:
            # Cegah false match seperti "Roma" → "Romania": ratio harus ≥ 0.75
            ratio = min(len(tl), len(kl)) / max(len(tl), len(kl))
            if ratio >= 0.75:
                return v
    return None


def get_team_id(team_name: str) -> int | None:
    """Lookup WhoScored team ID saja (backward compat)."""
    info = get_team_info(team_name)
    return info[0] if info else None


# ─── Async scraper ─────────────────────────────────────────────────────────────

_COOKIE_CONSENT_SELECTORS = [
    "button:has-text('Accept All')",
    "button:has-text('Accept all')",
    "button:has-text('Accept Cookies')",
    "#CybotCookiebotDialogBodyButtonAccept",
    ".cookie-accept",
]


async def _warmup(page):
    """Homepage warm-up + dismiss cookie consent. Cukup dipanggil SEKALI per sesi browser."""
    try:
        logger.info("[WhoScored] Navigating to homepage...")
        # domcontentloaded (bukan "load") — cukup utk set cookie Cloudflare; homepage WS berat,
        # "load" sering timeout 60s sia-sia. Non-fatal kalau gagal.
        await page.goto("https://www.whoscored.com/", wait_until="domcontentloaded", timeout=60_000)
        await asyncio.sleep(2)
        logger.info(f"[WhoScored] Homepage title: {await page.title()}")
    except Exception as e:
        logger.warning(f"[WhoScored] Homepage: {e}")

    for consent_sel in _COOKIE_CONSENT_SELECTORS:
        try:
            await page.click(consent_sel, timeout=3_000)
            logger.info(f"[WhoScored] Cookie consent dismissed: {consent_sel}")
            await asyncio.sleep(1)
            break
        except Exception:
            pass


async def _is_cf_challenge(page) -> bool:
    """Deteksi Cloudflare challenge / block (IP ke-flag) dari judul halaman."""
    try:
        t = (await page.title() or "").lower()
    except Exception:
        return False
    return any(s in t for s in (
        "just a moment", "attention required", "access denied",
        "verifying you are human", "verification",
    ))


async def _scrape_one_team_page(page, team_id: int, team_slug: str) -> list[dict]:
    """
    Navigasi ke team show page (di page yang SUDAH warm-up), tunggu tabel render,
    extract semua tab. Returns [] jika gagal/tak render. Tidak buka/tutup browser.
    """
    team_url = f"https://www.whoscored.com/teams/{team_id}/show/{team_slug}"
    try:
        logger.info(f"[WhoScored] Navigating to: {team_url}")
        await page.goto(team_url, wait_until="domcontentloaded", timeout=60_000)
        await asyncio.sleep(5)
        logger.info(f"[WhoScored] Page title: {await page.title()} | URL: {page.url}")
    except Exception as e:
        logger.warning(f"[WhoScored] Navigate gagal: {e}")
        return []

    try:
        await page.wait_for_selector("#top-player-stats-summary-grid tbody tr", timeout=30_000)
    except Exception:
        logger.warning("[WhoScored] Tabel summary tidak render")
        return []

    return await _scrape_team_stats_from_page(page)


async def _scrape_whoscored_async(team_id: int, team_slug: str) -> list[dict]:
    """
    Scrape player statistics untuk satu tim dari WhoScored.
    Strategi: navigasi ke /teams/{id}/show/{slug}, tunggu tabel AngularJS render.
    Returns list of player dicts, atau [] jika gagal.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await context.new_page()
        await _warmup(page)
        players = await _scrape_one_team_page(page, team_id, team_slug)
        await browser.close()

    logger.info(f"[WhoScored] team_id={team_id}: {len(players)} players parsed")
    return players


# ─── JS helper (shared by all extractors) ─────────────────────────────────────

_JS_EXTRACT = r"""(args) => {
    const [tableSel, fieldMap] = args;
    const table = document.querySelector(tableSel);
    if (!table) return {};
    const ths = Array.from(table.querySelectorAll('thead th'));
    const colMap = {};
    ths.forEach((th, i) => { const sn = th.getAttribute('data-stat-name'); if (sn) colMap[sn] = i; });
    const out = {};
    Array.from(table.querySelectorAll('tbody tr')).forEach(row => {
        const link = row.querySelector('a.player-link[href*="/players/"]');
        if (!link) return;
        const m = link.href.match(/\/players\/(\d+)\/show\//i);
        if (!m) return;
        const pid = parseInt(m[1]);
        const cells = Array.from(row.querySelectorAll('td')).map(td => td.textContent.trim().replace(/\s+/g, ' '));
        const stats = {};
        for (const [statName, field] of Object.entries(fieldMap)) {
            const idx = colMap[statName];
            if (idx === undefined || idx >= cells.length) { stats[field] = null; continue; }
            const v = cells[idx].trim();
            // Kosong atau "-" → simpan null (bukan skip)
            if (!v || v === '-' || v === 'N/A') { stats[field] = null; continue; }
            const n = parseFloat(v.split('(')[0].trim());
            stats[field] = isNaN(n) ? null : n;
        }
        // Selalu simpan row jika ada player link (meski semua null)
        out[pid] = stats;
    });
    return out;
}"""

# Tab configuration: each tab defines its stat_key, table selector, and field map.
# Rating key per tab: "Rating" → mapped to tab-specific field.
_TAB_CONFIGS = [
    {
        "tab_href":  "#team-squad-stats-summary",
        "tab_name":  "summary",
        "stat_key":  "summary",
        "table_sel": "#statistics-table-summary #top-player-stats-summary-grid",
        "field_map": {
            "Apps":              "appearances",
            "minsPlayed":        "minutes",
            "goal":              "goals",
            "assistTotal":       "assists",
            "yellowCard":        "yellow_cards",
            "redCard":           "red_cards",
            "shotsPerGame":      "shots_pg",
            "passSuccess":       "pass_accuracy",
            "aerialWonPerGame":  "aerial_won_pg",
            "manOfTheMatch":     "motm",
            "Rating":            "avg_rating",
        },
    },
    {
        "tab_href":  "#team-squad-stats-defensive",
        "tab_name":  "defensive",
        "stat_key":  "defensive",
        "table_sel": "#statistics-table-defensive #top-player-stats-summary-grid",
        "field_map": {
            "Apps":                   "appearances",
            "minsPlayed":             "minutes",
            "tacklePerGame":          "tackles_pg",
            "interceptionPerGame":    "interceptions_pg",
            "foulsPerGame":           "fouls_pg",
            "clearancePerGame":       "clearances_pg",
            "outfielderBlockPerGame": "blocks_pg",
            "Rating":                 "def_rating",
        },
    },
    {
        "tab_href":  "#team-squad-stats-offensive",
        "tab_name":  "offensive",
        "stat_key":  "offensive",
        "table_sel": "#statistics-table-offensive #top-player-stats-summary-grid",
        "field_map": {
            "Apps":                "appearances",
            "minsPlayed":          "minutes",
            "goal":                "goals",
            "assistTotal":         "assists",
            "shotsPerGame":        "shots_pg",
            "keyPassPerGame":      "key_passes_pg",
            "dribbleWonPerGame":   "dribbles_pg",
            "foulGivenPerGame":    "fouled_pg",
            "offsideGivenPerGame": "offsides_pg",
            "dispossessedPerGame": "dispossessed_pg",
            "turnoverPerGame":     "turnovers_pg",
            "Rating":              "off_rating",
        },
    },
    {
        "tab_href":  "#team-squad-stats-passing",
        "tab_name":  "passing",
        "stat_key":  "passing",
        "table_sel": "#statistics-table-passing #top-player-stats-summary-grid",
        "field_map": {
            "Apps":                       "appearances",
            "minsPlayed":                 "minutes",
            "keyPassPerGame":             "key_passes_pg",
            "totalPassesPerGame":         "passes_pg",
            "passSuccess":                "pass_accuracy",
            "accurateCrossesPerGame":     "cross_accuracy",
            "accurateLongPassPerGame":    "long_balls_pg",
            "accurateThroughBallPerGame": "through_balls_pg",
            "Rating":                     "pass_rating",
        },
    },
    {
        "tab_href":  "#team-squad-stats-xg",
        "tab_name":  "xg",
        "stat_key":  "xg",
        "table_sel": "#statistics-table-xg #top-player-stats-summary-grid",
        "field_map": {
            "Apps":        "appearances",
            "minsPlayed":  "minutes",
            "xG":          "xg_total",
            "goal":        "goals",
            "xGDiff":      "xg_diff",
            "xGPerNinety": "xg_pg",
            "totalShots":  "shots_total",
            "xGPerShot":   "xg_per_shot",
            "Rating":      "xg_rating",
        },
    },
]


async def _click_tab_and_wait(page, tab_href: str, stat_key: str):
    """Klik tab via MouseEvent bubbles agar AngularJS event handler aktif."""
    loading_sel = f"#statistics-table-{stat_key}-loading"
    # Semua tab pakai tabel ID yang sama: #top-player-stats-summary-grid
    # WhoScored hanya memindahkan tabel ke dalam container tab yang aktif
    grid_sel    = f"#statistics-table-{stat_key} #top-player-stats-summary-grid tbody tr"

    # Dismiss overlay lagi sebelum klik (overlay bisa re-appear)
    await _dismiss_overlays(page)

    # Dispatch real MouseEvent via JS — ini yang dikenali AngularJS
    clicked = await page.evaluate(f"""
        () => {{
            const el = document.querySelector('a[href="{tab_href}"]');
            if (!el) return false;
            el.dispatchEvent(new MouseEvent('click', {{bubbles: true, cancelable: true, view: window}}));
            return true;
        }}
    """)
    if clicked:
        logger.info(f"[WhoScored] Tab dispatched: {tab_href}")
    else:
        logger.warning(f"[WhoScored] Tab element not found: {tab_href}")
        return

    # Tunggu loading spinner hilang
    try:
        await page.wait_for_function(
            f'() => {{ const el = document.querySelector("{loading_sel}"); return !el || el.style.display === "none"; }}',
            timeout=20_000,
        )
    except Exception:
        pass

    # Tunggu baris tabel muncul
    try:
        await page.wait_for_selector(grid_sel, timeout=15_000)
        logger.info(f"[WhoScored] Grid {stat_key} ready")
    except Exception:
        logger.warning(f"[WhoScored] Grid {stat_key} belum muncul setelah 15s")
        # Debug: cari semua tabel/grid aktif di halaman
        debug = await page.evaluate("""
            () => {
                const info = {};
                // Semua table dengan id
                info.tables = Array.from(document.querySelectorAll('table[id]')).map(t => ({
                    id: t.id,
                    rows: t.querySelectorAll('tbody tr').length,
                    visible: t.offsetParent !== null,
                }));
                // Semua div[id] yang mengandung kata "stats" atau "squad"
                info.statsDivs = Array.from(document.querySelectorAll('div[id]'))
                    .filter(d => /stats|squad|player/i.test(d.id))
                    .map(d => ({
                        id: d.id,
                        display: window.getComputedStyle(d).display,
                        children: d.children.length,
                        tables: d.querySelectorAll('table').length,
                    }));
                return info;
            }
        """)
        logger.info(f"[WhoScored] PAGE DEBUG after {tab_href}: tables={debug.get('tables')} statsDivs={debug.get('statsDivs')}")

    await asyncio.sleep(0.5)


async def _click_field_and_wait(page, field_value: str, stat_key: str):
    """Toggle Overall/Home/Away via dispatchEvent agar AngularJS memprosesnya."""
    loading_sel = f"#statistics-table-{stat_key}-loading"
    try:
        clicked = await page.evaluate(f"""
            () => {{
                let el = document.querySelector('#statistics-mini-filter-{stat_key} dl#field a.option[data-value="{field_value}"]');
                if (!el) el = document.querySelector('dl#field a.option[data-value="{field_value}"]');
                if (!el) return false;
                el.dispatchEvent(new MouseEvent('click', {{bubbles: true, cancelable: true, view: window}}));
                return true;
            }}
        """)
        if not clicked:
            logger.debug(f"[WhoScored] Field option '{field_value}' not found for {stat_key}")
            return
        # Tunggu loading indicator selesai
        try:
            await page.wait_for_function(
                f'() => {{ const el = document.querySelector("{loading_sel}"); return !el || el.style.display === "none"; }}',
                timeout=15_000,
            )
        except Exception:
            pass
        await asyncio.sleep(1)  # Beri waktu AngularJS re-render tabel
    except Exception as e:
        logger.debug(f"[WhoScored] Field toggle {field_value} on {stat_key}: {e}")


async def _extract_rows(page, table_sel: str, field_map: dict) -> dict:
    """Extract stats dari tabel yang sedang aktif. Returns {int_pid: {field: val}}."""
    try:
        result = await page.evaluate(_JS_EXTRACT, [table_sel, field_map])
        return {int(k): v for k, v in (result or {}).items()}
    except Exception as e:
        logger.warning(f"[WhoScored] _extract_rows ({table_sel}): {e}")
        return {}


async def _extract_summary_players(page) -> list[dict]:
    """
    Extract Summary tab Overall — player metadata + stats.
    Returns list[dict] dengan player_id, player_name, age, position + Summary stats.
    """
    try:
        players = await page.evaluate(r"""
            () => {
                const table = document.querySelector('#top-player-stats-summary-grid');
                if (!table) return [];
                const ths = Array.from(table.querySelectorAll('thead th'));
                const colMap = {};
                ths.forEach((th, i) => { const sn = th.getAttribute('data-stat-name'); if (sn) colMap[sn] = i; });
                const _v = (cells, sn) => {
                    const idx = colMap[sn];
                    if (idx === undefined || idx >= cells.length) return null;
                    const v = cells[idx].trim();
                    if (!v || v === '-') return null;
                    const n = parseFloat(v.split('(')[0].trim());
                    return isNaN(n) ? null : n;
                };
                return Array.from(table.querySelectorAll('tbody tr')).map(row => {
                    const link = row.querySelector('a.player-link[href*="/players/"]');
                    if (!link) return null;
                    const m = link.href.match(/\/players\/(\d+)\/show\//i);
                    if (!m) return null;
                    const player_id = parseInt(m[1]);
                    const span = link.querySelector('span.iconize-icon-left');
                    const player_name = span
                        ? (span.childNodes[0] || {}).textContent?.trim() || link.textContent.trim()
                        : link.textContent.trim();
                    const metas = Array.from(row.querySelectorAll('.player-meta-data'))
                        .map(s => s.textContent.trim()).filter(s => s);
                    const age = metas[0] ? parseInt(metas[0]) : null;
                    const position = metas[1] ? metas[1].replace(/^,\s*/, '').trim() : null;
                    const cells = Array.from(row.querySelectorAll('td')).map(td => td.textContent.trim().replace(/\s+/g, ' '));
                    const appsIdx = colMap['Apps'];
                    const appsRaw = appsIdx !== undefined ? (cells[appsIdx] || '') : '';
                    const appearances = appsRaw ? parseInt(appsRaw) : null;
                    return {
                        player_id,
                        player_name,
                        age:           isNaN(age) ? null : age,
                        position,
                        appearances:   isNaN(appearances) ? null : appearances,
                        minutes:       _v(cells, 'minsPlayed'),
                        goals:         _v(cells, 'goal'),
                        assists:       _v(cells, 'assistTotal'),
                        yellow_cards:  _v(cells, 'yellowCard'),
                        red_cards:     _v(cells, 'redCard'),
                        shots_pg:      _v(cells, 'shotsPerGame'),
                        pass_accuracy: _v(cells, 'passSuccess'),
                        aerial_won_pg: _v(cells, 'aerialWonPerGame'),
                        motm:          _v(cells, 'manOfTheMatch'),
                        avg_rating:    _v(cells, 'Rating'),
                    };
                }).filter(r => r !== null);
            }
        """)
        logger.info(f"[WhoScored] Summary extracted {len(players)} players")
        return players or []
    except Exception as e:
        logger.warning(f"[WhoScored] _extract_summary_players: {e}")
        return []


async def _dismiss_overlays(page):
    """Sembunyikan overlay/iklan yang menghalangi klik tab."""
    try:
        await page.evaluate("""
            () => {
                // Sembunyikan elemen dengan class yang mengandung overlay pattern
                const selectors = [
                    '[class*="sc-np32r2"]',
                    '[class*="fDtvqm"]',
                    '.qc-cmp2-ui',
                    '#qc-cmp2-ui',
                    '.didomi-popup-container',
                    '#sp-cc',
                    '.evidon-banner',
                ];
                selectors.forEach(sel => {
                    document.querySelectorAll(sel).forEach(el => {
                        el.style.display = 'none';
                        el.style.visibility = 'hidden';
                        el.style.pointerEvents = 'none';
                    });
                });
                // Hapus semua elemen dengan position fixed/absolute yang menutupi halaman
                document.querySelectorAll('body > div, body > section').forEach(el => {
                    const style = window.getComputedStyle(el);
                    if (style.position === 'fixed' || style.zIndex > 1000) {
                        const rect = el.getBoundingClientRect();
                        if (rect.width > window.innerWidth * 0.5 && rect.height > 100) {
                            el.style.display = 'none';
                        }
                    }
                });
            }
        """)
        logger.info("[WhoScored] Overlays dismissed")
    except Exception as e:
        logger.debug(f"[WhoScored] Dismiss overlays: {e}")


async def _scrape_team_stats_from_page(page) -> list[dict]:
    """
    Shared: extract semua tab (Summary/Defensive/Offensive/Passing/xG)
    untuk Overall + Home + Away.
    Halaman harus sudah di-load dan #top-player-stats-summary-grid sudah render.
    Returns list[dict] siap insert ke PlayerStats.
    """
    import json as _json

    # Dismiss overlay sebelum mulai scrape tab
    await _dismiss_overlays(page)

    # ── 0. Pastikan filter Summary = Overall sebelum extract metadata ──
    # WhoScored kadang default ke "Home" — klik explicit ke Overall
    await _click_field_and_wait(page, "Overall", "summary")

    # ── 1. Summary Overall — metadata + stats ──
    players = await _extract_summary_players(page)
    if not players:
        return []
    pid_map = {p["player_id"]: p for p in players if p.get("player_id")}

    # home/away accumulator: {pid: {tab_name: {field: val}}}
    home_acc: dict[int, dict] = {pid: {} for pid in pid_map}
    away_acc: dict[int, dict] = {pid: {} for pid in pid_map}

    # ── 2. Loop setiap tab: Overall → merge ke pid_map; Home/Away → accumulate ──
    for cfg in _TAB_CONFIGS:
        tab_href  = cfg["tab_href"]
        tab_name  = cfg["tab_name"]
        stat_key  = cfg["stat_key"]
        table_sel = cfg["table_sel"]
        field_map = cfg["field_map"]

        # Klik tab (aktifkan)
        await _click_tab_and_wait(page, tab_href, stat_key)

        for field_value in ("Overall", "Home", "Away"):
            await _click_field_and_wait(page, field_value, stat_key)
            rows = await _extract_rows(page, table_sel, field_map)
            logger.info(f"[WhoScored] {tab_name}/{field_value}: {len(rows)} players")

            for pid, stats in rows.items():
                if pid not in pid_map:
                    continue
                if field_value == "Overall" and tab_name != "summary":
                    # Summary Overall sudah diambil, skip duplikasi
                    pid_map[pid].update({k: v for k, v in stats.items() if v is not None})
                elif field_value == "Home":
                    home_acc[pid][tab_name] = stats
                elif field_value == "Away":
                    away_acc[pid][tab_name] = stats

        # Reset ke Overall sebelum tab berikutnya
        await _click_field_and_wait(page, "Overall", stat_key)

    # ── 3. Update flat home/away columns dari summary split ──
    for pid in pid_map:
        hs = home_acc[pid].get("summary", {})
        as_ = away_acc[pid].get("summary", {})
        if hs:
            pid_map[pid].update({
                "home_goals": hs.get("goals"), "home_rating": hs.get("avg_rating"),
                "home_appearances": hs.get("appearances"),
            })
        if as_:
            pid_map[pid].update({
                "away_goals": as_.get("goals"), "away_rating": as_.get("avg_rating"),
                "away_appearances": as_.get("appearances"),
            })

    # ── 4. Serialize home/away JSON ──
    for pid in pid_map:
        pid_map[pid]["home_stats"] = _json.dumps(home_acc.get(pid, {}), ensure_ascii=False)
        pid_map[pid]["away_stats"] = _json.dumps(away_acc.get(pid, {}), ensure_ascii=False)

    return players


# ─── Match URL scraper (Option A: manual URL input) ────────────────────────────

async def _scrape_from_match_url_async(match_url: str) -> dict[str, list[dict]]:
    """
    Navigasi ke WhoScored match preview page, klik .team-link home+away,
    scrape stats setiap tim. Returns {"home": [...], "away": [...]}.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await context.new_page()

        # ── Navigasi ke match preview page ──
        # Pakai "commit" (response diterima) bukan "load" (semua resource selesai)
        # karena WhoScored berat — kita cuma butuh a.team-link muncul
        logger.info(f"[WhoScored] Navigating to match URL: {match_url}")
        try:
            await page.goto(match_url, wait_until="commit", timeout=30_000)
        except Exception as e:
            logger.warning(f"[WhoScored] goto commit gagal ({e}), lanjut...")
        # Tunggu a.team-link muncul (max 30s setelah commit)
        try:
            await page.wait_for_selector("a.team-link", timeout=30_000)
        except Exception as e:
            logger.warning(f"[WhoScored] a.team-link tidak muncul: {e}")
            await browser.close()
            return {"home": [], "away": []}
        logger.info(f"[WhoScored] Match page ready: {await page.title()}")

        # ── Cari unique .team-link (home + away) via JS — deduplicate by href ──
        try:
            unique_links = await page.evaluate("""
                () => {
                    const seen = new Set();
                    const result = [];
                    for (const el of document.querySelectorAll('a.team-link')) {
                        const href = el.getAttribute('href');
                        if (href && !seen.has(href)) {
                            seen.add(href);
                            result.push({ text: el.textContent.trim(), href: el.href });
                        }
                    }
                    return result;
                }
            """)
            logger.info(f"[WhoScored] Unique team-links: {unique_links}")
        except Exception as e:
            logger.warning(f"[WhoScored] Tidak menemukan .team-link: {e}")
            await browser.close()
            return {"home": [], "away": []}

        if len(unique_links) < 2:
            logger.warning(f"[WhoScored] Hanya {len(unique_links)} unique team-link, perlu 2: {unique_links}")
            await browser.close()
            return {"home": [], "away": []}

        # Ekstrak URL kedua tim
        team_urls = []
        for link_info in unique_links[:2]:
            href = link_info["href"]
            if not href.startswith("http"):
                href = f"https://www.whoscored.com{href}"
            team_urls.append((link_info["text"], href))

        results = {}
        for label, (team_text, team_url) in zip(["home", "away"], team_urls):
            try:
                logger.info(f"[WhoScored] Navigating to {label} team: '{team_text}' → {team_url}")
                try:
                    await page.goto(team_url, wait_until="commit", timeout=30_000)
                except Exception as e:
                    logger.warning(f"[WhoScored] {label} goto commit gagal ({e}), lanjut...")
                # Tunggu tabel muncul (AngularJS render) — tidak perlu full page load
                # Tunggu dua tahap:
                # 1. #team-squad-stats (div statis, muncul cepat)
                # 2. tbody tr di dalam tabel summary (AngularJS render — lebih lambat)
                try:
                    await page.wait_for_selector("#team-squad-stats", timeout=30_000)
                except Exception:
                    logger.warning(f"[WhoScored] {label}: #team-squad-stats tidak muncul")
                    results[label] = []
                    continue
                try:
                    await page.wait_for_selector(
                        "#top-player-stats-summary-grid tbody tr",
                        timeout=30_000,
                    )
                except Exception:
                    logger.warning(f"[WhoScored] {label}: tabel summary belum render setelah 30s")
                    results[label] = []
                    continue
                logger.info(f"[WhoScored] {label} team page ready: {await page.title()}")
                players = await _scrape_team_stats_from_page(page)
                logger.info(f"[WhoScored] {label}: {len(players)} players")
                results[label] = players

            except Exception as e:
                logger.warning(f"[WhoScored] Error scraping {label} team '{team_text}': {e}")
                results[label] = []

        await browser.close()
        return results


def scrape_from_match_url(match_url: str) -> dict[str, list[dict]]:
    """
    Sync wrapper untuk scrape WhoScored dari match preview URL.
    Returns {"home": [...], "away": [...]} — bisa kosong jika gagal.
    """
    logger.info(f"[WhoScored] scrape_from_match_url: {match_url}")
    try:
        return asyncio.run(_scrape_from_match_url_async(match_url))
    except Exception as e:
        logger.warning(f"[WhoScored] scrape_from_match_url gagal: {e}")
        return {"home": [], "away": []}


# ─── League (tournament-level) scraper ─────────────────────────────────────────

# Slug suffix tim yang BUKAN tim senior (youth/wanita/cadangan murni).
# CATATAN: -ii (Jerman) & -b (Spanyol) SAH (tim reserve/filial main di 3.Liga/Segunda) → JANGAN dibuang.
_NON_SENIOR_RE = re.compile(
    r"-(u1[5-9]|u2[0-3]|women|fem|femminile|primavera|reserves)$", re.I
)


async def _discover_league_roster_async(page, tournament_path: str) -> list[dict]:
    """
    Resolve roster liga dari halaman tournament WhoScored (page sudah warm-up).
    Anti-gotcha (off-season): pilih STAGE REGULER dari dropdown (buang Playoff/Qualification),
    lalu ambil daftar tim dari halaman TeamStatistics stage tsb. Returns [{id,slug,name}].
    """
    url = "https://www.whoscored.com" + tournament_path
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await asyncio.sleep(6)
    except Exception as e:
        logger.warning(f"[WhoScored][league] roster nav gagal: {e}")
        return []

    # Cari URL stage reguler dari dropdown stage (option dgn /Stages/ di value)
    stage_opts = await page.evaluate(r"""() => {
        const o = [];
        document.querySelectorAll('select option').forEach(e => {
          const v = e.value || '';
          if (/\/Stages\//i.test(v)) o.push({text: (e.textContent||'').trim(), href: v});
        });
        return o;
    }""")
    reg = [o for o in stage_opts
           if not re.search(r"playoff|qualif|relegation|promotion|apertura|clausura|group", o["text"], re.I)]
    target = reg or stage_opts
    if target:
        href = target[0]["href"]
        if not href.startswith("http"):
            href = "https://www.whoscored.com" + href
        teamstats_url = re.sub(r"/Show/", "/TeamStatistics/", href, flags=re.I)
        try:
            logger.info(f"[WhoScored][league] stage reguler → {teamstats_url}")
            await page.goto(teamstats_url, wait_until="domcontentloaded", timeout=60_000)
            await asyncio.sleep(6)
        except Exception as e:
            logger.warning(f"[WhoScored][league] teamstats nav gagal: {e}")

    teams = await page.evaluate(r"""() => {
        const m = {};
        document.querySelectorAll("a[href*='/teams/'],a[href*='/Teams/']").forEach(a => {
          const h = a.getAttribute('href') || '';
          const mm = h.match(/\/[Tt]eams\/(\d+)\/show\/([a-z0-9\-]+)/i);
          if (mm) m[mm[1]] = {id: parseInt(mm[1]), slug: mm[2], name: (a.textContent||'').trim()};
        });
        return Object.values(m);
    }""")
    teams = [t for t in teams if not _NON_SENIOR_RE.search("/" + t["slug"])]
    logger.info(f"[WhoScored][league] roster discovered: {len(teams)} tim")
    return teams


async def _scrape_league_async(league: str, tournament_path: str, progress_cb=None) -> dict:
    """
    Scrape SELURUH skuad satu liga dalam SATU sesi browser (warm-up sekali, loop tim).
    Abort anggun + simpan parsial kalau kena Cloudflare challenge (IP flag).
    progress_cb(done:int, total:int, current:str|None) dipanggil tiap tim selesai.
    """
    import random
    from playwright.async_api import async_playwright

    result = {"league": league, "teams": [], "total": 0, "scraped": 0,
              "failed": [], "partial": False, "reason": None}

    async with async_playwright() as p:
        browser = await p.firefox.launch(headless=True)
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 768},
            locale="en-US",
            extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        page = await context.new_page()
        await _warmup(page)

        roster = await _discover_league_roster_async(page, tournament_path)
        result["total"] = len(roster)
        if not roster:
            result["reason"] = "roster discovery kosong (cek tournament_path / Cloudflare)"
            await browser.close()
            return result
        if progress_cb:
            progress_cb(0, len(roster), None)

        for i, t in enumerate(roster):
            players = await _scrape_one_team_page(page, t["id"], t["slug"])
            if not players:
                # Bedakan IP-flag (abort semua) vs render gagal transient (retry/skip)
                if await _is_cf_challenge(page):
                    result["partial"] = True
                    result["reason"] = f"Cloudflare challenge saat scrape '{t['name']}' — abort, hasil parsial disimpan"
                    logger.warning(f"[WhoScored][league] {result['reason']}")
                    break
                await asyncio.sleep(random.uniform(2, 4))
                players = await _scrape_one_team_page(page, t["id"], t["slug"])  # retry 1×
                if not players:
                    result["failed"].append(t["name"])
                    logger.warning(f"[WhoScored][league] '{t['name']}' kosong setelah retry — skip")
                    if progress_cb:
                        progress_cb(i + 1, len(roster), t["name"])
                    continue

            result["teams"].append({**t, "players": players})
            result["scraped"] += 1
            logger.info(f"[WhoScored][league] [{i+1}/{len(roster)}] {t['name']}: {len(players)} pemain")
            if progress_cb:
                progress_cb(i + 1, len(roster), t["name"])
            await asyncio.sleep(random.uniform(3, 6))  # jitter antar tim (anti rate-limit)

        await browser.close()

    return result


def scrape_whoscored_league(league: str, progress_cb=None) -> dict:
    """
    Sync wrapper: scrape seluruh skuad satu liga.
    Returns dict {league, teams:[{id,slug,name,players}], total, scraped, failed, partial, reason}.
    """
    path = WHOSCORED_TOURNAMENTS.get(league)
    if not path:
        logger.warning(f"[WhoScored] Liga '{league}' tidak ada di WHOSCORED_TOURNAMENTS")
        return {"league": league, "teams": [], "total": 0, "scraped": 0,
                "failed": [], "partial": False, "reason": "liga tidak ada di WHOSCORED_TOURNAMENTS"}
    logger.info(f"[WhoScored] Scraping liga '{league}' (single-session)...")
    try:
        return asyncio.run(_scrape_league_async(league, path, progress_cb))
    except Exception as e:
        logger.warning(f"[WhoScored] scrape_whoscored_league gagal: {e}")
        return {"league": league, "teams": [], "total": 0, "scraped": 0,
                "failed": [], "partial": False, "reason": str(e)}


# ─── Sync wrapper ──────────────────────────────────────────────────────────────

def scrape_whoscored_team(team_name: str) -> list[dict]:
    """
    Sync wrapper. Returns list player dicts, atau [] jika gagal.
    Caller harus fallback ke Sofascore jika return [].
    """
    info = get_team_info(team_name)
    if not info:
        logger.info(f"[WhoScored] Team '{team_name}' tidak ada di mapping — skip")
        return []

    team_id, team_slug = info
    logger.info(f"[WhoScored] Scraping team '{team_name}' (id={team_id}, slug={team_slug})...")
    try:
        return asyncio.run(_scrape_whoscored_async(team_id, team_slug))
    except Exception as e:
        logger.warning(f"[WhoScored] Scraping failed untuk '{team_name}': {e}")
        return []
