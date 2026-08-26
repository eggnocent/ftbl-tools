"""Provider-neutral domestic competition and cup-format registry.

This module deliberately has no ``backend.*`` imports.  Scraper adapters and
core prediction code can therefore share the same competition vocabulary
without introducing a core/service/scraper import cycle.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
import re
from typing import Literal


CompetitionKind = Literal["DOMESTIC_LEAGUE", "DOMESTIC_CUP"]
TieFormat = Literal["SINGLE_LEG", "TWO_LEG", "UNKNOWN"]
VenueMode = Literal["HOME", "NEUTRAL", "UNKNOWN"]


@dataclass(frozen=True)
class CompetitionSpec:
    name: str
    country: str
    country_code: str
    kind: CompetitionKind
    pyramid_level: int | None = None
    aliases: tuple[str, ...] = ()
    provider_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class CupFormatRule:
    tie_format: TieFormat
    venue_mode: VenueMode
    source: str


_COUNTRY_CODES = {
    "England": "ENG", "Spain": "ESP", "Italy": "ITA", "Germany": "DEU",
    "France": "FRA", "Netherlands": "NLD", "Portugal": "PRT", "Turkey": "TUR",
    "Scotland": "SCO", "Belgium": "BEL", "Russia": "RUS", "Greece": "GRC",
    "Austria": "AUT", "Switzerland": "CHE", "Croatia": "HRV", "Denmark": "DNK",
    "Sweden": "SWE", "Norway": "NOR", "Poland": "POL", "Czech Republic": "CZE",
    "Romania": "ROU", "Serbia": "SRB", "UAE": "ARE", "Qatar": "QAT",
    "Iran": "IRN", "China": "CHN", "Australia": "AUS", "India": "IND",
    "Thailand": "THA", "Brazil": "BRA", "Argentina": "ARG", "Colombia": "COL",
    "Chile": "CHL", "Uruguay": "URY", "Peru": "PER", "USA": "USA",
    "Mexico": "MEX", "Japan": "JPN", "South Korea": "KOR", "Saudi Arabia": "SAU",
    "Egypt": "EGY", "Morocco": "MAR", "Indonesia": "IDN",
}

# Ordered strongest-to-weakest.  The order is the pyramid level and is never
# inferred from a display-name suffix at runtime.
DOMESTIC_PYRAMIDS = MappingProxyType({
    "England": ("Premier League", "Championship", "League One", "League Two"),
    "Spain": ("La Liga", "La Liga 2"),
    "Italy": ("Serie A", "Serie B"),
    "Germany": ("Bundesliga", "2. Bundesliga", "3. Liga"),
    "France": ("Ligue 1", "Ligue 2"),
    "Netherlands": ("Eredivisie", "Eerste Divisie"),
    "Portugal": ("Primeira Liga", "Liga Portugal 2"),
    "Turkey": ("Süper Lig", "TFF First League"),
    "Scotland": ("Scottish Premiership", "Scottish Championship"),
    "Belgium": ("Pro League", "Challenger Pro League"),
    "Russia": ("Russian Premier League", "Russian National League"),
    "Greece": ("Super League", "Super League 2"),
    "Austria": ("Austrian Bundesliga", "Austrian 2. Liga"),
    "Switzerland": ("Swiss Super League", "Swiss Challenge League"),
    "Croatia": ("HNL", "Croatian 1. NL"),
    "Denmark": ("Danish Superliga", "Danish 1st Division"),
    "Sweden": ("Allsvenskan", "Superettan"),
    "Norway": ("Eliteserien", "Norwegian 1st Division"),
    "Poland": ("Ekstraklasa", "I Liga"),
    "Czech Republic": ("Fortuna Liga", "Czech FNL"),
    "Romania": ("Romanian Superliga", "Liga II"),
    "Serbia": ("SuperLiga", "Serbian First League"),
    "UAE": ("Arabian Gulf League", "UAE First Division"),
    "Qatar": ("Qatar Stars League", "Qatar League 2"),
    "Iran": ("Persian Gulf Pro League", "Azadegan League"),
    "China": ("Chinese Super League", "China League One", "China League Two"),
    "Australia": ("A-League Men",),
    "India": ("ISL", "I-League"),
    "Thailand": ("Thai League 1", "Thai League 2", "Thai League 3"),
    "Brazil": ("Brasileirão Série A", "Brasileirão Série B"),
    "Argentina": ("Liga Profesional", "Primera Nacional"),
    "Colombia": ("Liga BetPlay", "Colombian Primera B"),
    "Chile": ("Chilean Primera División", "Chilean Primera B"),
    "Uruguay": ("Uruguayan Primera", "Uruguayan Segunda"),
    "Peru": ("Liga 1 Peru", "Liga 2 Peru"),
    "USA": ("MLS", "USL Championship"),
    "Mexico": ("Liga MX", "Liga de Expansión MX"),
    "Japan": ("J1 League", "J2 League"),
    "South Korea": ("K League 1", "K League 2"),
    "Saudi Arabia": ("Saudi Pro League", "Saudi First Division"),
    "Egypt": ("Egyptian Premier League",),
    "Morocco": ("Botola Pro", "Botola Pro 2"),
    "Indonesia": ("Liga 1", "Liga 2"),
})

DOMESTIC_CUPS_BY_COUNTRY = MappingProxyType({
    "England": ("FA Cup", "Carabao Cup"),
    "Spain": ("Copa del Rey",), "Italy": ("Coppa Italia",),
    "Germany": ("DFB-Pokal",), "France": ("Coupe de France",),
    "Netherlands": ("KNVB Cup",), "Portugal": ("Taça de Portugal",),
    "Turkey": ("Turkish Cup",),
    "Scotland": ("Scottish Cup", "Scottish League Cup"),
    "Belgium": ("Belgian Cup",), "Russia": ("Russian Cup",),
    "Greece": ("Greek Cup",), "Austria": ("ÖFB Cup",),
    "Switzerland": ("Swiss Cup",), "Croatia": ("Croatian Cup",),
    "Denmark": ("Danish Cup",), "Sweden": ("Swedish Cup",),
    "Norway": ("Norwegian Cup",), "Poland": ("Polish Cup",),
    "Czech Republic": ("Czech Cup",), "Romania": ("Romanian Cup",),
    "Serbia": ("Serbian Cup",), "UAE": ("UAE League Cup",),
    "Qatar": ("Amir Cup",), "Iran": ("Hazfi Cup",),
    "China": ("Chinese FA Cup",), "Australia": ("Australia Cup",),
    "Thailand": ("Thai League Cup",), "Brazil": ("Copa do Brasil",),
    "Argentina": ("Copa Argentina",), "Colombia": ("Copa Colombia",),
    "Chile": ("Copa Chile",), "Uruguay": ("Copa Uruguay",),
    "USA": ("US Open Cup",), "Japan": ("Emperor's Cup",),
    "South Korea": ("Korean FA Cup",), "Saudi Arabia": ("King's Cup",),
    "Egypt": ("Egypt Cup",), "Morocco": ("Throne Cup",),
})

_ALIASES = {
    "Belgian Pro League": "Pro League",
    "Brazilian Serie A": "Brasileirão Série A",
    "Brazilian Serie B": "Brasileirão Série B",
    "Argentine Liga Profesional": "Liga Profesional",
    "Argentine Liga Profesional de Fútbol": "Liga Profesional",
    "Argentine Nacional B": "Primera Nacional",
    "Colombian Primera A": "Liga BetPlay",
    "Japanese J.League": "J1 League",
    "Mexican Liga BBVA MX": "Liga MX",
    "Mexican Liga de Expansión MX": "Liga de Expansión MX",
    "Australian A-League Men": "A-League Men",
    "Indian Super League": "ISL",
    "Indian I-League": "I-League",
    "U.S. Open Cup": "US Open Cup",
}

_ESPN_PROVIDER_KEYS = {
    "Premier League": "eng.1", "Championship": "eng.2", "League One": "eng.3",
    "League Two": "eng.4", "La Liga": "esp.1", "La Liga 2": "esp.2",
    "Serie A": "ita.1", "Serie B": "ita.2", "Bundesliga": "ger.1",
    "2. Bundesliga": "ger.2", "3. Liga": "ger.3", "Ligue 1": "fra.1",
    "Ligue 2": "fra.2", "Eredivisie": "ned.1", "Eerste Divisie": "ned.2",
    "Primeira Liga": "por.1", "Liga Portugal 2": "por.2", "Süper Lig": "tur.1",
    "TFF First League": "tur.2", "Scottish Premiership": "sco.1",
    "Scottish Championship": "sco.2", "Pro League": "bel.1",
    "Challenger Pro League": "bel.2", "Russian Premier League": "rus.1",
    "Russian National League": "rus.2", "Super League": "gre.1",
    "Super League 2": "gre.2", "Austrian Bundesliga": "aut.1",
    "Austrian 2. Liga": "aut.2", "Swiss Super League": "sui.1",
    "Swiss Challenge League": "sui.2", "HNL": "cro.1", "Croatian 1. NL": "cro.2",
    "Danish Superliga": "den.1", "Danish 1st Division": "den.2",
    "Allsvenskan": "swe.1", "Superettan": "swe.2", "Eliteserien": "nor.1",
    "Norwegian 1st Division": "nor.2", "Ekstraklasa": "pol.1", "I Liga": "pol.2",
    "Fortuna Liga": "cze.1", "Czech FNL": "cze.2", "Romanian Superliga": "rou.1",
    "Liga II": "rou.2", "SuperLiga": "srb.1", "Serbian First League": "srb.2",
    "Arabian Gulf League": "uae.1", "UAE First Division": "uae.2",
    "Qatar Stars League": "qat.1", "Qatar League 2": "qat.2",
    "Persian Gulf Pro League": "irn.1", "Azadegan League": "irn.2",
    "Chinese Super League": "chn.1", "China League One": "chn.2",
    "China League Two": "chn.3", "A-League Men": "aus.1", "ISL": "ind.1",
    "I-League": "ind.2", "Thai League 1": "tha.1", "Thai League 2": "tha.2",
    "Thai League 3": "tha.3", "Brasileirão Série A": "bra.1",
    "Brasileirão Série B": "bra.2", "Liga Profesional": "arg.1",
    "Primera Nacional": "arg.2", "Liga BetPlay": "col.1",
    "Colombian Primera B": "col.2", "Chilean Primera División": "chi.1",
    "Chilean Primera B": "chi.1.promotion.relegation", "Uruguayan Primera": "uru.1",
    "Uruguayan Segunda": "uru.2", "Liga 1 Peru": "per.1", "Liga 2 Peru": "per.2",
    "MLS": "usa.1", "USL Championship": "usa.usl.1", "Liga MX": "mex.1",
    "Liga de Expansión MX": "mex.2", "J1 League": "jpn.1", "J2 League": "jpn.2",
    "K League 1": "kor.1", "K League 2": "kor.2", "Saudi Pro League": "ksa.1",
    "Saudi First Division": "ksa.2", "Egyptian Premier League": "egy.1",
    "Botola Pro": "mar.1", "Botola Pro 2": "mar.2", "Liga 1": "idn.1",
    "FA Cup": "eng.fa", "Carabao Cup": "eng.league_cup",
    "Copa del Rey": "esp.copa_del_rey", "Coppa Italia": "ita.coppa_italia",
    "DFB-Pokal": "ger.dfb_pokal", "Coupe de France": "fra.coupe_de_france",
    "KNVB Cup": "ned.cup", "Taça de Portugal": "por.taca.portugal",
    "Turkish Cup": "tur.cup", "Scottish Cup": "sco.tennents",
    "Scottish League Cup": "sco.cis", "Belgian Cup": "bel.cup",
    "Russian Cup": "rus.cup", "Greek Cup": "gre.cup", "ÖFB Cup": "aut.cup",
    "Swiss Cup": "sui.cup", "Croatian Cup": "cro.cup", "Danish Cup": "den.cup",
    "Swedish Cup": "swe.cup", "Norwegian Cup": "nor.cup", "Polish Cup": "pol.cup",
    "Czech Cup": "cze.cup", "Romanian Cup": "rou.cup", "Serbian Cup": "srb.cup",
    "UAE League Cup": "uae.cup", "Amir Cup": "qat.cup", "Hazfi Cup": "irn.cup",
    "Chinese FA Cup": "chn.fa_cup", "Australia Cup": "aus.cup",
    "Thai League Cup": "tha.cup", "Copa do Brasil": "bra.copa_do_brazil",
    "Copa Argentina": "arg.copa", "Copa Colombia": "col.copa",
    "Copa Chile": "chi.copa_chi", "Copa Uruguay": "uru.cup",
    "US Open Cup": "usa.open", "Emperor's Cup": "jpn.emp_cup",
    "Korean FA Cup": "kor.fa_cup", "King's Cup": "ksa.kings.cup",
    "Egypt Cup": "egy.cup", "Throne Cup": "mar.cup",
}


def _build_specs() -> tuple[CompetitionSpec, ...]:
    rows: list[CompetitionSpec] = []
    reverse_aliases: dict[str, list[str]] = {}
    for alias, canonical in _ALIASES.items():
        reverse_aliases.setdefault(canonical, []).append(alias)
    for country, leagues in DOMESTIC_PYRAMIDS.items():
        for level, name in enumerate(leagues, start=1):
            provider_key = _ESPN_PROVIDER_KEYS.get(name)
            rows.append(CompetitionSpec(
                name=name, country=country, country_code=_COUNTRY_CODES[country],
                kind="DOMESTIC_LEAGUE", pyramid_level=level,
                aliases=tuple(reverse_aliases.get(name, ())),
                provider_keys=(provider_key,) if provider_key else (),
            ))
    for country, cups in DOMESTIC_CUPS_BY_COUNTRY.items():
        for name in cups:
            provider_key = _ESPN_PROVIDER_KEYS.get(name)
            rows.append(CompetitionSpec(
                name=name, country=country, country_code=_COUNTRY_CODES[country],
                kind="DOMESTIC_CUP", aliases=tuple(reverse_aliases.get(name, ())),
                provider_keys=(provider_key,) if provider_key else (),
            ))
    return tuple(rows)


COMPETITIONS = _build_specs()
_BY_KEY: dict[str, CompetitionSpec] = {}
for _spec in COMPETITIONS:
    for _key in (_spec.name, *_spec.aliases, *_spec.provider_keys):
        _BY_KEY[_key.strip().casefold()] = _spec

DOMESTIC_CUP_NAMES = frozenset(
    key for spec in COMPETITIONS if spec.kind == "DOMESTIC_CUP" for key in (spec.name, *spec.aliases)
)
DOMESTIC_LEAGUE_NAMES = frozenset(
    key for spec in COMPETITIONS if spec.kind == "DOMESTIC_LEAGUE" for key in (spec.name, *spec.aliases)
)
ESPN_COMPETITION_KEYS = MappingProxyType(dict(_ESPN_PROVIDER_KEYS))
DOMESTIC_COMPETITIONS_BY_COUNTRY = MappingProxyType({
    country: [*DOMESTIC_PYRAMIDS.get(country, ()), *DOMESTIC_CUPS_BY_COUNTRY.get(country, ())]
    for country in DOMESTIC_PYRAMIDS
})


def competition_spec(value: str | None) -> CompetitionSpec | None:
    if not value:
        return None
    return _BY_KEY.get(str(value).strip().casefold())


def canonical_competition_name(value: str | None) -> str | None:
    spec = competition_spec(value)
    return spec.name if spec else None


def domestic_leagues_for_competition(value: str | None) -> tuple[CompetitionSpec, ...]:
    spec = competition_spec(value)
    if not spec:
        return ()
    return tuple(
        row for row in COMPETITIONS
        if row.country_code == spec.country_code and row.kind == "DOMESTIC_LEAGUE"
    )


def parse_round_number(round_name: str | None) -> int | None:
    if not round_name:
        return None
    text = str(round_name).strip().casefold()
    word_numbers = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
    for word, value in word_numbers.items():
        if re.search(rf"\b{word}\b", text):
            return value
    match = re.search(r"\b(?:round\s*)?(\d+)(?:st|nd|rd|th)?\b", text)
    return int(match.group(1)) if match else None


def canonical_round_name(
    round_name: str | None,
    round_number: int | None = None,
) -> str | None:
    """Preserve provider text, or materialize a stable name from its number."""
    text = str(round_name or "").strip()
    if text:
        return text
    return f"Round {int(round_number)}" if round_number is not None else None


def resolve_cup_format_rule(
    competition: str | None,
    season: str | None,
    round_name: str | None,
    round_number: int | None = None,
) -> CupFormatRule | None:
    """Return only versioned rules we can state without guessing."""
    canonical = canonical_competition_name(competition)
    if canonical not in {"Carabao Cup", "FA Cup"}:
        return None
    try:
        season_start = int(str(season).split("-", 1)[0])
    except (TypeError, ValueError):
        return None
    if season_start < 2024:
        return None
    text = str(round_name or "").strip().casefold()
    number = round_number if round_number is not None else parse_round_number(round_name)
    if "semi" in text:
        return CupFormatRule("TWO_LEG" if canonical == "Carabao Cup" else "SINGLE_LEG", "HOME", "domestic_rule_v2")
    if "final" in text and "semi" not in text:
        return CupFormatRule("SINGLE_LEG", "NEUTRAL", "domestic_rule_v2")
    if canonical == "Carabao Cup" and (number in {1, 2, 3, 4, 5} or "quarter" in text):
        return CupFormatRule("SINGLE_LEG", "HOME", "domestic_rule_v2")
    if canonical == "FA Cup" and (number is not None or any(token in text for token in ("round", "quarter"))):
        return CupFormatRule("SINGLE_LEG", "HOME", "domestic_rule_v2")
    return None


__all__ = (
    "COMPETITIONS", "CompetitionSpec", "CupFormatRule",
    "DOMESTIC_COMPETITIONS_BY_COUNTRY", "DOMESTIC_CUP_NAMES",
    "DOMESTIC_CUPS_BY_COUNTRY", "DOMESTIC_LEAGUE_NAMES", "DOMESTIC_PYRAMIDS",
    "ESPN_COMPETITION_KEYS",
    "canonical_competition_name", "canonical_round_name", "competition_spec", "domestic_leagues_for_competition",
    "parse_round_number", "resolve_cup_format_rule",
)
