import logging
import os
import uuid
import hashlib
import copy
from sqlalchemy.orm import Session
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

_WIB = ZoneInfo("Asia/Jakarta")


def _now_wib_naive() -> datetime:
    """"Sekarang" dalam frame yang SAMA dengan `Match.match_date` (WIB-naive).

    `match_date` disimpan WIB-naive, tapi cutoff PIT dulu membandingkannya dengan
    `datetime.utcnow()` — beda 7 jam. Efeknya HANYA di cabang match UPCOMING (di
    situ `min()` memilih "sekarang"), dan arahnya membuat cutoff 7 jam TERLALU
    AWAL sehingga hasil pertandingan 7 jam terakhir tak ikut terhitung. Replay
    historis tak terpengaruh (di situ `min()` memilih `match_date`).

    Perbaikan ini TIDAK PERNAH membuat cutoff lebih LAMBAT dari `match_date`
    (`min` tetap dipakai), jadi tak membuka jalur kebocoran baru — ia hanya
    berhenti membuang data yang sah.
    """
    return datetime.now(_WIB).replace(tzinfo=None)

from backend.models.database import Match, TeamStats, Prediction, AccuracyLog, Standing, MatchStatistics, MatchLineup, PlayerStats, MatchOdds
from backend.scraper.espn import (
    TIER_A_LEAGUES,
    TIER_B_LEAGUES,
    canonical_season,
    season_date_bounds,
)
from backend.services.llm_service import predict_match
from backend.core.prediction_llm_budget import get_or_create_budget
from backend.core.timeframes import (
    availability_cutoff_utc,
    wib_naive_to_utc_naive,
)
from backend.services.team_identity_service import resolve_team_stats_row
from backend.services.domestic_cup_input_scope import (
    load_scoped_team_history,
    resolve_prediction_input_scope,
    scoped_match_stats_average,
)
from backend.services.form_calculator import (
    calculate_form, get_days_since_last_match,
)
from backend.services import odds_service
from backend.core.math.poisson import _first_not_none
from backend.core.prediction.venue_xg_shrink import shrink_nb_variance, shrink_venue_xg
from backend.core.prediction.seasonal_stats_blend import (
    LAMBDA_RATE_KEYS,
    applied_confidence_haircut,
    blend_lambda_inputs,
    prior_season_key,
)
from backend.core.prediction.prior_xg_resolver import native_xg_rates, resolve_prior_xg
from backend.core.prediction.xg_quality import assess_xg_evidence

logger = logging.getLogger(__name__)


def _legacy_lineup_context(row) -> tuple[dict | None, dict | None]:
    """Decode legacy Sofascore lineup without promoting absence-only rows.

    The legacy table stores arrays as JSON text.  In particular, ``"[]"`` is
    truthy in Python, which previously made an event-id/absence-only row look
    like a confirmed lineup.  Keep such availability information visible to
    the LLM as context, but exclude it from the confirmed-XI/player-lambda
    path unless that *team* has a formation or at least one named starter.
    """
    import json

    def _list(value) -> list[dict]:
        if isinstance(value, list):
            return value
        try:
            decoded = json.loads(value or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        return decoded if isinstance(decoded, list) else []

    def _side(formation, starters, bench, missing) -> dict | None:
        starter_list = _list(starters)
        missing_list = _list(missing)
        confirmed = bool(formation or starter_list)
        if not confirmed and not missing_list:
            return None
        payload = {
            "formation": formation,
            "starting": starter_list,
            "bench": _list(bench),
            "availability_confidence": "confirmed_lineup" if confirmed else "context_only",
        }
        if confirmed:
            payload["missing"] = missing_list
        else:
            # Preserve it for transparent LLM context only.  `missing` stays
            # empty, so absence ownership/player module cannot amplify an
            # unconfirmed legacy row into a lambda adjustment.
            payload["missing"] = []
            payload["context_missing"] = missing_list
        return payload

    return (
        _side(row.home_formation, row.home_starting, row.home_bench, row.home_missing),
        _side(row.away_formation, row.away_starting, row.away_bench, row.away_missing),
    )


def _player_module_lambda_skip_reasons(*, apply_enabled: bool, status: str | None,
                                       has_adj_lambda: bool) -> list[str]:
    """Return the real per-team reason a player multiplier was not injected."""
    reasons = []
    if not apply_enabled:
        reasons.append("mode_or_killswitch")
    if status != "ACTIVE":
        reasons.append(f"status={status or 'UNKNOWN'}")
    if not has_adj_lambda:
        reasons.append("adj_lambda_missing")
    return reasons


def _apply_player_module_lambda(stats: dict, side: str, multiplier: float, *,
                                apply_enabled: bool, status: str | None) -> dict:
    """Apply to the actual baseline without manufacturing opponent-xGA lineage.

    A separate fallback carrier preserves downstream OffEff eligibility and
    leaves the season xG denominator used by L5 momentum untouched.
    """
    import math
    source = next((key for key in ('adj_lambda', f'xg_{side}_pm', 'xg_per_match')
                   if isinstance(stats.get(key), (float, int))
                   and math.isfinite(stats[key]) and stats[key] > 0), None)
    reasons = _player_module_lambda_skip_reasons(
        apply_enabled=apply_enabled, status=status, has_adj_lambda=source is not None)
    if reasons:
        return {'applied': False, 'source': source, 'reasons': reasons}
    before = stats[source]
    after = round(max(0.3, min(4.5, before * multiplier)), 3)
    carrier = 'adj_lambda' if source == 'adj_lambda' else '_player_module_fallback_lambda'
    stats[carrier] = after
    return {'applied': True, 'source': source, 'before': before, 'after': after,
            'carrier': carrier, 'reasons': []}

# Kompetisi tanpa stats musim penuh yang reliable — dipakai untuk fallback logic.
#
# DITURUNKAN dari `espn.CUP_LEAGUES`, tak lagi diketik ulang. Dulu daftar ini
# berisi 14 cup klub sementara registri ingest sudah mengenal 50 → 35 cup
# (Copa do Brasil, Copa Argentina, Copa Colombia, King's Cup, Scottish Cup, …)
# diam-diam diperlakukan sebagai LIGA oleh seluruh logika hilir: venue split
# dipercaya penuh alih-alih di-blend 50%, koreksi HA liga ikut jalan, dan baris
# cup tak dikecualikan dari pool stats domestik. Yang paling nyata: `US Open Cup`
# — 78 laga di DB — memakai ejaan yang TIDAK ada di daftar lama (`U.S. Open Cup`,
# 0 laga), jadi kompetisi itu memang tak pernah dapat perlakuan cup.
#
# Registri ingest dipilih sebagai sumber kebenaran karena di situlah kompetisi
# didaftarkan saat pertama dikenal; menyalinnya ke sini berarti setiap cup baru
# harus diingat manusia di dua tempat — kelas bug yang sama dengan `_XGA_LEAGUES`
# dan `_ESPN_DEAD_SLUGS`. Dijaga `tests/test_cup_league_registry.py`.
from backend.scraper.espn import CUP_LEAGUES as _ESPN_CUP_LEAGUES

_CUP_LEAGUES = set(_ESPN_CUP_LEAGUES)

# Kompetisi timnas — diperlakukan seperti cup (neutral venue, no season stats)
_NT_COMPETITIONS = {
    "FIFA World Cup",
    "UEFA WC Qualifiers", "CONMEBOL WC Qualifiers", "CONCACAF WC Qualifiers",
    "AFC WC Qualifiers", "CAF WC Qualifiers",
    "UEFA Nations League", "CONCACAF Nations League",
    "FIFA Friendlies",
    "Copa America", "EURO", "Africa Cup of Nations", "AFC Asian Cup",
}
# NT masuk _CUP_LEAGUES agar venue split di-blend 50% → overall (neutral venue)
_CUP_LEAGUES = _CUP_LEAGUES | _NT_COMPETITIONS

# Season sentinel milik harness backtest (league_pit.py / nt_pit.py). Baris ini
# koeksis dengan baris produksi di TeamStats — fallback query WAJIB mengecualikannya
# agar predict produksi yang jalan bersamaan dengan backtest tidak membaca stats PIT.
_SENTINEL_SEASONS = ("PIT", "NT_PIT")

# Minimum matches agar stats kompetisi dianggap reliable
# UEFA group stage maks ~8 match — naikkan threshold agar tim UEFA fallback ke liga domestik
_MIN_MATCHES_FOR_COMPETITION_STATS = 20

# Liga legacy yang pernah di-skip LLM Turn 1 — Poisson lebih akurat dari LLM
# pada backtest lama. Mulai 2026-08-08, kontrak produksi user berubah:
# semua liga Tier A (WhoScored) dan Tier B (Sofascore) WAJIB pakai DeepSeek/LLM
# tanpa terkecuali. Karena itu daftar ini hanya boleh berlaku untuk liga di luar
# Tier A/B.
# Backtest qwen3.5:4b lama: LLM solo 33% vs Poisson 42%, LLM DIVERGE 11%.
# Re-tested 2026-04-25 dengan gpt-4.1-mini di J1 (n=100): BB drop 64% (LLM_OFF)
# → 59% (LLM_ON). LLM still hurts J1 selection meski model lebih baru — likely
# karena training data underweight di J-League teams. Historical note only; Tier
# A/B override di bawah menang atas skip-list ini.
_SKIP_LLM_LEAGUES: set[str] = {
    "J1 League",
    "J2 League",
    "Liga 1",       # Indonesia
    "Liga 2",       # Indonesia
    "K League 1",
    "K League 2",
    "Chinese Super League",
    "A-League",
}
_LLM_REQUIRED_LEAGUES: set[str] = set(TIER_A_LEAGUES) | set(TIER_B_LEAGUES)


def _should_skip_llm_turn1(league: str | None) -> bool:
    """Return True hanya untuk legacy skip di luar Tier A/B.

    Tier A/B adalah liga produksi utama yang datanya sudah kita harden lewat
    WhoScored/Sofascore/FotMob identities; user explicitly wants DeepSeek for
    both tiers without exceptions.
    """
    if not league:
        return False
    if league in _LLM_REQUIRED_LEAGUES:
        return False
    return league in _SKIP_LLM_LEAGUES

# ESPN match name → TeamStats name untuk liga yang nama timnya beda antara ESPN vs Sofascore scraper.
# None = skip (tim tidak ada di TeamStats, hindari false fuzzy match ke tim lain).
# Dipakai di _get_enriched_stats() sebagai fallback sebelum fuzzy.
# Harus sinkron dengan _ESPN_TO_TEAMSTATS di routes.py.
_ESPN_TO_TS: dict[str, str | None] = {
    # ── Eliteserien ──
    "Tromso":               "Tromsø IL",
    "Lillestrom":           "Lillestrøm SK",
    "Hamarkameratene":      "HamKam",
    "Aalesund":             "Aalesunds FK",
    # ── Allsvenskan ──
    "Djurgården":           "Djurgårdens IF",
    # ── Liga Profesional (Argentina) ──
    "Lanús":                "CA Lanús",
    "Belgrano (Córdoba)":   "Club Atlético Belgrano",
    "Talleres (Córdoba)":   "CA Talleres",
    "Central Córdoba (Santiago del Estero)": "Central Córdoba",
    "Unión (Santa Fe)":     "Club Atlético Unión de Santa Fe",
    # ── Liga 1 Peru ──
    "ADT":                  "Asociación Deportiva Tarma",
    "UTC":                  "Universidad Técnica de Cajamarca",
    "Alianza Atlético":     "Alianza Atlético de Sullana",
    "Atlético Grau":        "Club Atlético Grau",
    "Cienciano del Cusco":  "Cienciano",
    "Deportivo Moquegua":   "CD Moquegua",
    "Los Chankas":          "Los Chankas CYC",
    "Universitario":        "Universitario de Deportes",
    # ── Uruguayan Primera ── ('Nacional' aman global: ESPN Portugal pakai
    # 'C.D. Nacional' exact match, tak pernah konsultasi map; query league-scoped)
    "Nacional":             "C.D. Nacional",
    "Juventud":             "Juventud de Las Piedras",
    "Wanderers":            "Montevideo Wanderers",
    # ── Liga BetPlay (Colombia) ──
    "Alianza FC":           "Alianza Valledupar FC",
    "Águilas Doradas":      "Rionegro Águilas Doradas",
    # ── ISL (India) ──
    "SC East Bengal":       "East Bengal FC",
    "Sporting Club Delhi":  "Sporting Delhi",
    # ── Thai League 1 ──
    "Bangkok United":       "True Bangkok United",
    # ── Liga 1 (Indonesia) ──
    "Persija":              "Persija Jakarta",
    "Persib":               "Persib Bandung",
    "Arema Indonesia":      "Arema FC",
    "Bhayangkara Surabaya": "Bhayangkara Presisi Lampung FC",
    # ── Russian Premier League ──
    "Krylia Sovetov":       "Krylya Sovetov Samara",
    "Dinamo Moscow":        "Dynamo Moscow",
    "Dynamo Makhachkala":   "Dinamo Makhachkala",
    "Nizhny Novgorod":      "Pari Nizhny Novgorod",
    # ── Fortuna Liga (Czech) ──
    "AC Sparta Praha":      "Sparta Prague",
    "SK Sigma Olomouc":     "Sigma Olomouc",
    # ── HNL (Croatia) ──
    "HNK Rijeka":           "Rijeka",
    # ── SuperLiga (Serbia) ──
    "FK Crvena zvezda":     "Red Star Belgrade",
    # ── Romanian Superliga ──
    "Csíkszereda":          "FK Csíkszereda Miercurea Ciuc",
    "Otelul Galati":        "SC Oțelul Galați",
    # ── Colombian Primera A / Liga BetPlay ──
    "Águilas Doradas":      "Rionegro Águilas Doradas",
    "Atlético Junior":      "Junior Barranquilla",
    # ── Malaysian Super League ──
    "Kelantan United":      "Kelantan The Real Warriors FC",
    # ── A-League Men ──
    "Wellington Phoenix FC": "Wellington Phoenix",
    "Melbourne City FC":     "Melbourne City",
    # ── ISL (India) ──
    "SC East Bengal":       "East Bengal FC",
    "Kerala Blasters FC":   "Kerala Blasters",
    "Sporting Club Delhi":  "Sporting Delhi",
    "Inter Kashi":          "Inter Kashi FC",
    # ── Pro League (Belgium) ──
    "Royal Charleroi SC":   "RC Sporting Charleroi",
    # ── League Two ──
    "Barrow":               "Barrow AFC",
    # ── Liga Profesional (Argentina) ──
    "Belgrano (Córdoba)":                       "Club Atlético Belgrano",
    "Central Córdoba (Santiago del Estero)":    "Central Córdoba",
    "Talleres (Córdoba)":                       "CA Talleres",
    "Unión (Santa Fe)":                         "Club Atlético Unión de Santa Fe",
    # ── Primera Nacional (Argentina) ──
    "Chacarita Juniors":            "Club Atlético Chacarita Juniors",
    "Colón (Santa Fe)":             "Club Atletico Colón",
    "Godoy Cruz Antonio Tomba":     "Godoy Cruz",
    "Midland":                      "Ferrocarril Midland",
    "Mitre (Santiago del Estero)":  "CA Mitre",
    "Quilmes":                      "Quilmes Atlético Club",
    # ── Uruguayan Primera ──
    "Juventud":             "Juventud de Las Piedras",
    "Wanderers":            "Montevideo Wanderers",
    # ── Explicit skip — tidak ada di TeamStats, cegah false fuzzy match ──
    "Melbourne Victory":    None,   # beda dari Melbourne City
    "Al Raed":              None,   # beda dari Al Riyadh
    "Deportivo Madryn":     None,   # beda dari Deportivo Morón
    "Hapoel Hadera":        None,   # beda dari Hapoel Haifa
}


# Kolom keluarga xG di TeamStats LEGACY memakai 0.0 sebagai sentinel "kolom
# sumber kosong", bukan nilai terobservasi (doktrin sama dengan guard xG-nol di
# scrape_xg_only dan _pos() di klasifikasi tier — xG 0.0 semusim tidak ada di
# dunia nyata). Sejak λ-selection pindah ke _first_not_none (nol = data), 0.0
# sentinel bisa lolos jadi λ_raw → wajib dinormalisasi ke None di boundary baca
# legacy ini. Jalur snapshot canonical TIDAK lewat sini (swap arbitration
# terjadi setelahnya) — di sana nol memang valid by design.
_LEGACY_ZERO_SENTINEL_XG_KEYS = (
    "xg", "xga", "xg_per_match", "xga_per_match",
    "xg_last5", "xga_last5",
    "xg_home_pm", "xga_home_pm", "xg_away_pm", "xga_away_pm",
    "xg_home_last5", "xga_home_last5", "xg_away_last5", "xga_away_last5",
    "sc_xg_per_match", "sc_xga_per_match",
    "ws_xg_per_match", "ws_xga_per_match",
)

_RECENT_XG_KEYS = (
    "xg_last5", "xga_last5",
    "xg_home_last5", "xga_home_last5",
    "xg_away_last5", "xga_away_last5",
)
_MIN_CURRENT_XG_MATCHES_FOR_L5 = 3


def resolve_whoscored_lambda_pair(
    overall_xg, overall_xga, home_xg, away_xg, home_xga, away_xga,
) -> tuple:
    """(xg_home, xg_away, xga_home, xga_away) dari WhoScored.

    Split venue (scope Home/Away) dipakai bila tersedia; bila tidak, fallback
    netral dari pasangan overall — mempertahankan perilaku lama untuk provider
    yang tak membawa split.
    """
    return (
        home_xg if home_xg is not None else overall_xg,
        away_xg if away_xg is not None else overall_xg,
        home_xga if home_xga is not None else overall_xga,
        away_xga if away_xga is not None else overall_xga,
    )


def gate_whoscored_venue_by_sample(
    xg_home, xg_away, xga_home, xga_away, home_apps, away_apps, min_matches: int,
) -> tuple[tuple, list[str]]:
    """Nol-kan split venue WhoScored yang sampel per-venue-nya < `min_matches`.

    Mengembalikan `((xg_home, xg_away, xga_home, xga_away), venue_ditahan)`.
    Nilai yang di-None-kan TIDAK dibuang dari rantai λ: `resolve_whoscored_lambda_pair`
    akan memakai baseline overall untuk venue itu. Dipisah sebagai fungsi murni
    supaya gerbangnya bisa diuji tanpa merakit `TeamStats`/DB.
    """
    dropped: list[str] = []
    if int(home_apps or 0) < min_matches:
        if xg_home is not None or xga_home is not None:
            dropped.append("home")
        xg_home = xga_home = None
    if int(away_apps or 0) < min_matches:
        if xg_away is not None or xga_away is not None:
            dropped.append("away")
        xg_away = xga_away = None
    return (xg_home, xg_away, xga_home, xga_away), dropped

# Sampel minimum sebelum agregat PIT boleh diterbitkan sebagai RATE MUSIM
# (`xg_home_pm` dkk), berbeda dari ambang L5 di atas walau nilainya sama:
# yang satu jendela 5-laga, yang satu rata-rata musim-sampai-kini. Disatukan
# jadi satu konstanta, keduanya akan bergeser bersama saat salah satunya
# di-tune — kesalahan "kategori terlalu kasar" yang sudah berulang di repo ini.
# Satu dial `VENUE_XG_MIN_MATCHES` dipakai bersama jalur tulis kolom di
# `routes._MIN_VENUE_XG_MATCHES`: keduanya menjawab pertanyaan kebijakan yang
# sama, jadi menyetel satu tanpa yang lain akan membuat keduanya berbeda diam.
_MIN_CURRENT_XG_MATCHES_FOR_RATE = max(1, int(os.getenv("VENUE_XG_MIN_MATCHES", "3")))


def _drop_zero_xg_sentinels(d: dict) -> list[str]:
    """Set kolom xG legacy bernilai ≤0 ke None; return daftar key yang di-drop."""
    dropped = []
    for key in _LEGACY_ZERO_SENTINEL_XG_KEYS:
        value = d.get(key)
        if isinstance(value, (int, float)) and value <= 0.0:
            d[key] = None
            dropped.append(key)
    return dropped


# Label provenance yang mengisi `stats_source` alih-alih nama kompetisi.
_ARBITRATED_SOURCE_PREFIXES = ("arbitrated:", "diagnostic:")


def effective_stats_league(stats: dict, match_league: str | None) -> str:
    """Kompetisi ASAL stats, sadar label provenance arbitrase.

    Setelah arbitrase sumber aktif, `stats_source` berisi label provenance
    (`arbitrated:<provider>`, `diagnostic:<arm>`), BUKAN nama kompetisi. Label
    itu bukan jawaban atas "kompetisi mana", jadi jatuh ke `stats_competition`
    lalu `league`, dan terakhir ke liga laga. Dipakai dua pembaca yang dulu
    menafsirkannya sendiri-sendiri: agregat PIT (`_seasonal_observed_rates`) dan
    penilaian data-quality — yang kedua sempat menandai stats satu-liga sebagai
    "dari kompetisi lain" hanya karena labelnya `arbitrated:*`.
    """
    raw = str(stats.get("stats_source") or "")
    if raw.startswith(_ARBITRATED_SOURCE_PREFIXES):
        return str(
            stats.get("stats_competition") or stats.get("league") or match_league or ""
        )
    return raw or str(match_league or "")


def _xg_or_none(value):
    """Nilai xG legacy valid hanya bila > 0 (0.0 = sentinel kosong)."""
    return value if value is not None and value > 0 else None


def _season_start_year(season: str | None) -> int:
    """Tahun MULAI musim sebagai int — pembanding recency lintas format.

    Canonical season punya dua bentuk: "YYYY-YYYY" (liga Eropa, split Jul–Jun)
    dan "YYYY" (liga kalender). Membandingkannya sebagai STRING salah begitu
    kedua format bercampur di satu tim, dan sentinel non-numerik ("NT") tak
    boleh ikut terurut sebagai musim. Tak dikenali → -1 (paling rendah).
    """
    if not season:
        return -1
    head = str(season).split("-", 1)[0].strip()
    return int(head) if head.isdigit() else -1


def _row_has_real_xg(row) -> bool:
    """Baris TeamStats punya xG RIIL di salah satu kolom keluarga xG.

    Memakai `_LEGACY_ZERO_SENTINEL_XG_KEYS` yang sama dengan sanitizer, bukan
    daftar sendiri — dua daftar paralel untuk konsep yang sama sudah dua kali
    jadi sumber bug di repo ini (`_XGA_LEAGUES`, lalu tag ws-vs-proxy).
    Doktrin zero-sentinel: 0.0 = "kolom kosong", jadi syaratnya > 0.
    """
    for key in _LEGACY_ZERO_SENTINEL_XG_KEYS:
        if _xg_or_none(getattr(row, key, None)) is not None:
            return True
    return False


class PredictionService:
    # model=None → ikut DEFAULT_MODEL (LLM_PROVIDER, default openai/gpt-4o-mini).
    # Dulu default kelas di-hardcode "qwen3.5:4b" → caller yang tak pass model
    # (skrip/harness) diam-diam menembak Ollama lokal yang sudah tak dipakai lagi
    # dan gagal 404, walau .env sudah openai.
    def __init__(self, db: Session, model: str | None = None, log_queue=None,
                 read_season: str | None = None):
        from backend.core.config import DEFAULT_MODEL as _DM
        self.db = db
        self.model = model or _DM
        self.log_queue = log_queue
        # Season untuk baca TeamStats. None = produksi (musim berjalan otomatis).
        # Di-set ke "2025-2026" dst. saat backtest musim lalu.
        self._read_season = read_season
        self._ha_ratio_cache: dict[tuple, float | None] = {}
        self._xg_eff_cache: dict[tuple, float | None] = {}
        # One predict call can materialize legacy + several arbitration shadow
        # modes.  Cache the identical PIT lookup within this service instance.
        self._seasonal_observed_cache: dict[tuple, tuple[int, dict[str, float]]] = {}
        self._seasonal_prior_cache: dict[tuple, tuple[dict[str, float] | None, str | None, int | None, dict]] = {}

    def _resolve_season(self, league: str) -> str | None:
        """Season yang dipakai untuk baca TeamStats.

        None = jangan filter season (liga NT punya sentinel sendiri "NT"/None).
        Produksi: canonical season musim berjalan. Backtest: self._read_season.
        """
        # Sentinel backtest (PIT/NT_PIT) di-request EKSPLISIT via read_season → honor
        # walau NT (NT normalnya season-agnostic → None). Tanpa ini jalur baca NT_PIT
        # PUTUS (sentinel di-exclude di fallback _query_team_stats) → backtest_nt_pit
        # diam-diam baca stats produksi NT yang BOCOR. Produksi tak pernah set sentinel.
        if self._read_season in _SENTINEL_SEASONS:
            return self._read_season
        if league in _NT_COMPETITIONS:
            return None
        return self._read_season or canonical_season(league)

    def _query_team_stats(
        self,
        team_name: str,
        league: str,
        canonical_team_id: int | None = None,
        *,
        available_as_of: datetime | None = None,
    ) -> "TeamStats | None":
        """Ambil 1 baris TeamStats untuk (team, league).

        Prefer season yang di-resolve (current/backtest); fallback ke season
        terbaru yang tersedia (mis. 26/27 belum di-scrape pas cutover Juli →
        tetap baca 25/26 daripada kosong).
        Fallback MENGECUALIKAN season sentinel backtest (PIT/NT_PIT) — ASCII
        "PIT" > "2025-2026" sehingga order desc memilihnya duluan → predict
        produksi yang concurrent dengan backtest bisa baca stats point-in-time.
        Sentinel hanya terbaca bila read_season memintanya eksplisit.
        """
        season = self._resolve_season(league)
        return resolve_team_stats_row(
            self.db,
            team_name,
            league,
            canonical_team_id=canonical_team_id,
            preferred_season=season,
            excluded_seasons=_SENTINEL_SEASONS,
            as_of=available_as_of,
        )

    def predict_by_match_id(self, match_id: int, backtest: bool = False, use_llm_turn1: bool = True,
                            persist: bool | None = None, dc_w: float | None = None,
                            llm_budget_id: str | None = None,
                            prediction_requested_at: datetime | None = None,
                            analysis_only: bool = False) -> dict:
        """
        Full pipeline: ambil data → hitung form → call Ollama → simpan prediksi.
        backtest=True: izinkan predict finished match, langsung evaluate vs hasil aktual.
        persist: tulis hasil ke Prediction/AccuracyLog/CLV-snapshot/Match.best_bet.
                 Default = not backtest. CATATAN: mode no-persist memanggil
                 db.rollback() di akhir → perubahan session yang BELUM di-commit
                 (termasuk milik caller, mis. baris sentinel harness) akan hilang;
                 commit dulu sebelum memanggil. Odds adalah prasyarat yang sudah
                 dikumpulkan oleh tahap scrape 1xBet sebelum prediksi; pipeline
                 ini hanya membaca snapshot tersebut dan tidak pernah fetch odds.
                 (isolasi: backtest/eksperimen TIDAK menimpa state produksi — dulu setiap
                 run backtest menghapus prediksi+AccuracyLog lama match tsb → meracuni
                 korpus kalibrasi/Platt/prior). Regenerasi korpus yang DISENGAJA
                 (backtest_25.py) pakai persist=true eksplisit.
        """
        if persist is None:
            persist = not backtest
        match = self.db.query(Match).filter(Match.id == match_id).first()
        if not match:
            return {"error": f"Match {match_id} not found"}

        if match.status == "finished" and not backtest:
            return {"error": "Match already finished, no prediction needed"}

        # One ID follows a deferred job retry through every DeepSeek branch,
        # including optional context/research calls that happen before Turn 1.
        llm_budget_id = llm_budget_id or uuid.uuid4().hex
        _prediction_llm_budget = get_or_create_budget(
            prediction_id=llm_budget_id, match_id=match.id, kickoff_at=match.match_date,
            prediction_requested_at=prediction_requested_at,
        )
        from backend.services.best_bet_aggressive_service import enabled as aggressive_best_bet_enabled, FINAL_SELECTION_RESERVE_S
        _aggressive_best_bet = aggressive_best_bet_enabled()
        if _aggressive_best_bet:
            _prediction_llm_budget.reserve_final_selection(FINAL_SELECTION_RESERVE_S)
        _temporal = _prediction_llm_budget.snapshot()
        _analysis_only = bool(analysis_only)
        if _temporal.get("temporal_gate_bypassed"):
            # PREMATCH_TEMPORAL_GATE_OFF=1 (audit). Jalur LLM + best-bet dibuka
            # untuk laga yang SUDAH kickoff, jadi hasilnya BUKAN prediksi
            # prematch dan tak boleh masuk korpus: baris seperti ini akan
            # terbaca prematch oleh AccuracyLog/Platt/prior dan mencemarinya
            # persis seperti artefak backtest pra-isolasi.  Karena itu persist
            # dimatikan DI SINI, bukan diserahkan ke kedisiplinan pemanggil.
            if persist:
                logger.warning(
                    "[PrematchTemporal] match_id=%s BYPASS aktif → persist dipaksa OFF "
                    "(hasil pasca-kickoff tak boleh masuk korpus)", match.id,
                )
            persist = False
            logger.warning(
                "[PrematchTemporal] match_id=%s GATE DILEWATI (PREMATCH_TEMPORAL_GATE_OFF=1) "
                "— terlambat %s ms dari deadline prematch; LLM & best-bet diaktifkan "
                "untuk AUDIT, hasil TIDAK disimpan",
                match.id, _temporal.get("deadline_lateness_ms"),
            )
        elif _temporal.get("temporal_status") == "KICKOFF_DEADLINE_EXPIRED":
            _analysis_only = True
            logger.info(
                "[PrematchTemporal] match_id=%s status=KICKOFF_DEADLINE_EXPIRED "
                "deadline_lateness_ms=%s — Python analysis only; provider ineligible",
                match.id, _temporal.get("deadline_lateness_ms"),
            )
        if _analysis_only:
            # The Python model output remains useful as retrospective analysis,
            # but no provider call or executable betting decision is admissible.
            use_llm_turn1 = False

        tag = f"[{match.home_team} vs {match.away_team}]"
        logger.info(f"{'─'*60}")
        logger.info(f"▶ PREDICT {tag} [{match.league}] (match_id={match_id})")
        _history_season = self._resolve_season(match.league)
        _history_cutoff = (
            min(match.match_date, _now_wib_naive())
            if match.match_date else None
        )
        # Event timestamps (`match_date`) are WIB-naive; scrape/update fields
        # are UTC-naive. Keep both cutoffs explicit so a naive comparison cannot
        # silently admit up to seven hours of post-kickoff data.
        _availability_cutoff = availability_cutoff_utc(match.match_date)
        _kickoff_availability = (
            wib_naive_to_utc_naive(match.match_date)
            if match.match_date else _availability_cutoff
        )
        # UEFA structure is resolved once, at the same UTC availability cutoff
        # as every other provider observation.  Downstream modules receive a
        # frozen policy object and are forbidden from re-inferring phase from a
        # month or fixture proximity.
        _uefa_competition_state = None
        _uefa_phase_policy = None
        _uefa_phase_candidate = None
        _uefa_code = None
        try:
            from backend.core.competition_formats import resolve_competition_code
            _uefa_code = resolve_competition_code(match.league)
            if _uefa_code:
                from backend.core.prediction.uefa_phase_policy import (
                    generic_uefa_phase_policy,
                    load_uefa_phase_artifact,
                    resolve_uefa_phase_policy,
                )
                from backend.core.prediction.uefa_phase_rollout import (
                    configure_uefa_phase_rollout,
                )
                from backend.services.uefa_phase_policy_service import (
                    load_uefa_rollout_authority,
                )
                from backend.services.competition_state import (
                    resolve_competition_match_state,
                )
                _uefa_competition_state = resolve_competition_match_state(
                    self.db,
                    match,
                    as_of_utc=_availability_cutoff,
                )
                _uefa_artifact = load_uefa_phase_artifact()
                _uefa_phase_candidate = resolve_uefa_phase_policy(
                    _uefa_competition_state,
                    _uefa_artifact,
                    kickoff_at=_kickoff_availability,
                    captured_at=_availability_cutoff,
                )
                _uefa_phase_control = generic_uefa_phase_policy(
                    _uefa_competition_state, _uefa_artifact,
                )
                _uefa_phase_policy = configure_uefa_phase_rollout(
                    match_id=match.id,
                    candidate_policy=_uefa_phase_candidate,
                    control_policy=_uefa_phase_control,
                    rollout_authority=load_uefa_rollout_authority(
                        self.db, _uefa_artifact,
                    ),
                )
                logger.info(
                    "       [UefaPhasePolicy] status=%s arm=%s phase=%s "
                    "profile=%s evidence=%s reasons=%s",
                    _uefa_phase_policy.get("rollout_status"),
                    _uefa_phase_policy.get("effective_arm"),
                    _uefa_phase_policy.get("phase_key"),
                    _uefa_phase_policy.get("profile_key"),
                    _uefa_phase_policy.get("evidence_mode"),
                    list(_uefa_phase_policy.get("reason_codes") or []),
                )
        except Exception as _uefa_policy_err:
            logger.warning(
                "       [UefaPhasePolicy] resolution failed; generic UEFA path retained: %s",
                _uefa_policy_err,
            )
            if _uefa_code:
                try:
                    from backend.core.prediction.uefa_phase_policy import (
                        generic_uefa_phase_policy,
                        load_uefa_phase_artifact,
                        resolve_uefa_phase_policy,
                    )
                    from backend.core.prediction.uefa_phase_rollout import (
                        configure_uefa_phase_rollout,
                    )
                    _fallback_state = {
                            "competition_code": _uefa_code,
                            "season_key": match.season,
                            "resolution_status": "UNRESOLVED",
                            "evidence_mode": "NONE",
                            "prediction_eligible": False,
                    }
                    _uefa_artifact = load_uefa_phase_artifact()
                    _uefa_phase_candidate = resolve_uefa_phase_policy(
                        _fallback_state, _uefa_artifact,
                        kickoff_at=_kickoff_availability,
                        captured_at=_availability_cutoff,
                    )
                    _uefa_phase_policy = configure_uefa_phase_rollout(
                        match_id=match.id,
                        candidate_policy=_uefa_phase_candidate,
                        control_policy=generic_uefa_phase_policy(
                            _fallback_state, _uefa_artifact,
                        ),
                        rollout_authority={},
                    )
                except Exception:
                    _uefa_phase_policy = None

        # Override LLM untuk legacy skip di luar Tier A/B.
        # Tier A/B wajib tetap DeepSeek/LLM sesuai kontrak produksi.
        if use_llm_turn1 and _should_skip_llm_turn1(match.league):
            use_llm_turn1 = False
            logger.info(f"  [LLM-SKIP] Liga '{match.league}' masuk legacy skip-list non-Tier A/B → LLM Turn 1 dimatikan")

        # 1. Ambil & enrich stats
        logger.info(f"  [1/8] Loading team stats...")
        _competition_context = None
        _domestic_cup_match_state = None
        if match.league in _ESPN_CUP_LEAGUES:
            try:
                from backend.services.domestic_cup_state import (
                    resolve_domestic_cup_state,
                )
                _domestic_state = resolve_domestic_cup_state(
                    self.db,
                    match,
                    as_of=_availability_cutoff,
                    event_as_of=_history_cutoff,
                )
                if _domestic_state is not None:
                    _competition_context = _domestic_state.context
                    _domestic_cup_match_state = _domestic_state.match_state
            except Exception as _cup_state_err:
                logger.warning(
                    "       [CupState] resolve failed; legacy fallback retained: %s",
                    _cup_state_err,
                )
        _input_scope = resolve_prediction_input_scope(
            match,
            _competition_context,
            default_season=_history_season,
        )
        _home_parent_competition = (
            _input_scope.home.competition_key
            if _input_scope.home.uses_parent_league else None
        )
        _away_parent_competition = (
            _input_scope.away.competition_key
            if _input_scope.away.uses_parent_league else None
        )
        home_stats = self._apply_goals_fallback(self._get_enriched_stats(
            match.home_team, match.league, match.home_canonical_team_id,
            season=_input_scope.home.season_key,
            cutoff_at=_history_cutoff, exclude_match_id=match.id,
            parent_competition=_home_parent_competition,
            available_as_of=_availability_cutoff,
        ))
        away_stats = self._apply_goals_fallback(self._get_enriched_stats(
            match.away_team, match.league, match.away_canonical_team_id,
            season=_input_scope.away.season_key,
            cutoff_at=_history_cutoff, exclude_match_id=match.id,
            parent_competition=_away_parent_competition,
            available_as_of=_availability_cutoff,
        ))
        _competition_stats_cutover = None
        if _competition_context:
            _competition_stats_cutover = {
                "home": self._cup_stats_cutover_side(
                    match.home_team, match.league, match.home_canonical_team_id,
                    _competition_context.home, home_stats,
                    available_as_of=_availability_cutoff,
                ),
                "away": self._cup_stats_cutover_side(
                    match.away_team, match.league, match.away_canonical_team_id,
                    _competition_context.away, away_stats,
                    available_as_of=_availability_cutoff,
                ),
            }
            _competition_stats_cutover["source_changed"] = any(
                side.get("source_changed")
                for side in _competition_stats_cutover.values()
                if isinstance(side, dict)
            )
            logger.info(
                "       [CupContext] status=%s parents=%s/%s gap=%s round=%s "
                "format=%s evidence=%s",
                _competition_context.resolution_status,
                _home_parent_competition,
                _away_parent_competition,
                _competition_context.division_gap,
                _competition_context.round_name,
                _competition_context.tie_format,
                _competition_context.provenance.get(
                    "match_metadata_evidence_mode", "FORWARD_PIT",
                ),
            )

        # Canonical source arbitration is fail-closed and defaults to legacy.
        # Shadow mode computes the candidate without changing production inputs.
        _source_arbitration = None
        _source_arbitration_error = None
        try:
            from backend.services.source_arbitration_service import (
                prepare_match_source_arbitration,
            )

            _source_arbitration = prepare_match_source_arbitration(
                self.db,
                match,
                home_stats,
                away_stats,
                backtest=backtest,
                availability_at=_availability_cutoff,
                kickoff_available_at=_kickoff_availability,
                competition_context=(
                    {
                        "home_parent_competition_key": _home_parent_competition,
                        "away_parent_competition_key": _away_parent_competition,
                    }
                    if _competition_context else None
                ),
            )
            if _source_arbitration.production_selected:
                home_stats = _source_arbitration.resolved_home_stats or home_stats
                away_stats = _source_arbitration.resolved_away_stats or away_stats
                logger.info(
                    "       [SourceArbitration] ACTIVE mode=%s tier=%s sources=%s",
                    _source_arbitration.configured_mode,
                    _source_arbitration.tier,
                    _source_arbitration.resolution.family_sources
                    if _source_arbitration.resolution
                    else {},
                )
            elif _source_arbitration.configured_mode != "legacy":
                logger.info(
                    "       [SourceArbitration] SHADOW mode=%s tier=%s ready=%s reasons=%s",
                    _source_arbitration.configured_mode,
                    _source_arbitration.tier,
                    _source_arbitration.candidate_ready,
                    _source_arbitration.reason_codes,
                )
        except Exception as _source_arb_err:
            _source_arbitration_error = str(_source_arb_err)[:500]
            logger.warning(
                "       [SourceArbitration] fallback to legacy (non-critical): %s",
                _source_arb_err,
            )

        # Early-season rates are shrunk to the completed prior season.  This is
        # applied after source arbitration so legacy and every candidate mode
        # feed the same λ policy into production/shadow comparison.
        home_stats, away_stats = self._apply_early_season_blending(
            match, home_stats, away_stats, _source_arbitration,
            available_as_of=_availability_cutoff,
        )

        # Venue-xG di-shrink ke rata-rata musim sesuai ukuran sampelnya, SEKALI di
        # sini — sebelum `adj_lambda`, λ ensemble, DCI, dan lambda-trace membacanya.
        # Menambalnya di tiap situs seleksi λ (ada 4+) akan melahirkan salinan yang
        # bisa drift; itu kelas bug yang berulang di repo ini.
        for _side, _st in (("home", home_stats), ("away", away_stats)):
            _shr = shrink_venue_xg(_st, _side)
            if _shr:
                logger.info(
                    "       [VenueShrink] %s %s %.3f → %.3f (n=%d, musim=%.3f, k=%g)",
                    _side, _shr["key"], _shr["before"], _shr["after"],
                    _shr["n"], _shr["season"], _shr["k"],
                )
            # Input NB = varians venue; ia di-shrink ke varians overall dengan k
            # YANG SAMA supaya mean (λ) dan variance lewat shrinkage yang identik.
            _vshr = shrink_nb_variance(_st, _side)
            if _vshr:
                logger.info(
                    "       [NBVarShrink] %s %s %.3f → %.3f (n=%s, overall=%.3f, k=%g)",
                    _side, _vshr["key"], _vshr["before"], _vshr["after"],
                    _vshr["n"] if _vshr["n"] is not None else "tak-tercatat",
                    _vshr["overall"], _vshr["k"],
                )

        h_xg = _first_not_none(
            home_stats.get("xg_home_last5"),
            home_stats.get("xg_home_pm"),
            home_stats.get("xg_per_match"),
        )
        a_xg = _first_not_none(
            away_stats.get("xg_away_last5"),
            away_stats.get("xg_away_pm"),
            away_stats.get("xg_per_match"),
        )
        logger.info(f"       xG/M → {match.home_team}: {h_xg} | {match.away_team}: {a_xg}")

        _ou_venue_keys = ("xg_home_pm", "xg_away_pm", "xg_home_last5", "xg_away_last5", "xga_home_pm", "xga_away_pm")
        _ou_venue_before = [{k: stats.get(k) for k in _ou_venue_keys} for stats in (home_stats, away_stats)]
        _CUP_VENUE_BLEND = 0.0
        # [Cup-C] Home advantage damp — blend venue stats toward overall for cup/knockout
        # Fully neutral tournaments (WC Finals, continental cups, friendlies): blend=1.0
        # Qualifiers/Nations League: blend=0.50 (some home advantage remains)
        # UEFA club: frozen phase profile; unresolved state contributes no
        # venue mutation. Final-neutral is forced to a full 1.0 blend.
        if match.league in _CUP_LEAGUES:
            _FULLY_NEUTRAL = {
                "FIFA World Cup", "Copa America", "EURO",
                "Africa Cup of Nations", "AFC Asian Cup",
                "FIFA Friendlies",
            }
            _UEFA_CLUB_COMPS = {"Champions League", "Europa League", "Conference League"}
            if match.league in _FULLY_NEUTRAL:
                _CUP_VENUE_BLEND = 1.0
            elif match.league in _UEFA_CLUB_COMPS:
                # Phase-5 owns venue neutrality at the paired lambda boundary;
                # mutating stats here would give CONTROL and PHASE different
                # baselines and invalidate the forward counterfactual.
                _CUP_VENUE_BLEND = 0.0
            else:
                _CUP_VENUE_BLEND = 0.50
            from backend.core.ablation import disabled as _abl_cupb
            if _abl_cupb("cup_blend"):
                _CUP_VENUE_BLEND = 0.0
            for _s in (home_stats, away_stats):
                _ovr_xg = _s.get("xg_per_match")
                if _ovr_xg is not None:
                    for _k in ("xg_home_pm", "xg_away_pm", "xg_home_last5", "xg_away_last5"):
                        if _s.get(_k) is not None:
                            _s[_k] = round(_s[_k] * (1 - _CUP_VENUE_BLEND) + _ovr_xg * _CUP_VENUE_BLEND, 3)
                _ovr_xga = _s.get("xga_per_match")
                if _ovr_xga is not None:
                    for _k in ("xga_home_pm", "xga_away_pm"):
                        if _s.get(_k) is not None:
                            _s[_k] = round(_s[_k] * (1 - _CUP_VENUE_BLEND) + _ovr_xga * _CUP_VENUE_BLEND, 3)
            logger.info(
                f"  [Cup-C] Venue blend={_CUP_VENUE_BLEND:.0%} ({match.league})"
            )

        for _idx, _stats in enumerate((home_stats, away_stats)):
            _stats["_ou_pre_venue"] = {"before": _ou_venue_before[_idx], "after": {k: _stats.get(k) for k in _ou_venue_keys}, "blend": _CUP_VENUE_BLEND}

        # [HA-Cal] Domestic league: blend venue stats toward overall when HA is weak
        # Research: PL ha_ratio=1.006 (zero HA) but stats encode HA +0.527 → λ_home overinflated.
        # Reuses identical pattern as cup venue blend above.
        _league_ha_ratio = None
        if match.league not in _CUP_LEAGUES:
            _ha_ratio = self._compute_league_ha_ratio(
                match.league,
                season=_history_season,
                cutoff_at=_history_cutoff,
                available_as_of=_availability_cutoff,
            )
            _league_ha_ratio = _ha_ratio
            if _ha_ratio is not None:
                if _ha_ratio < 1.05:
                    _LEAGUE_HA_BLEND = 0.40   # Near-zero HA (PL 2025/26 = 1.006)
                elif _ha_ratio < 1.15:
                    _LEAGUE_HA_BLEND = 0.25   # Weak HA
                elif _ha_ratio < 1.25:
                    _LEAGUE_HA_BLEND = 0.10   # Moderate HA
                else:
                    _LEAGUE_HA_BLEND = 0.0    # Strong HA — trust venue splits

                from backend.core.ablation import disabled as _abl
                if _LEAGUE_HA_BLEND > 0 and not _abl("ha_cal"):
                    for _s in (home_stats, away_stats):
                        _ovr_xg = _s.get("xg_per_match")
                        if _ovr_xg is not None:
                            for _k in ("xg_home_pm", "xg_away_pm", "xg_home_last5", "xg_away_last5"):
                                if _s.get(_k) is not None:
                                    _s[_k] = round(_s[_k] * (1 - _LEAGUE_HA_BLEND) + _ovr_xg * _LEAGUE_HA_BLEND, 3)
                        _ovr_xga = _s.get("xga_per_match")
                        if _ovr_xga is not None:
                            for _k in ("xga_home_pm", "xga_away_pm"):
                                if _s.get(_k) is not None:
                                    _s[_k] = round(_s[_k] * (1 - _LEAGUE_HA_BLEND) + _ovr_xga * _LEAGUE_HA_BLEND, 3)
                    logger.info(
                        f"  [HA-Cal] {match.league}: ha_ratio={_ha_ratio:.3f} → venue blend={_LEAGUE_HA_BLEND:.0%}"
                    )

        # Freeze the xG scale that exists immediately before LeagueEff.  This is
        # research-only provenance for the OffEff PIT evaluator; it is never
        # read by the production lambda calculation.
        _offeff_pre_league_eff = {
            "home": {
                "overall_xg_pm": home_stats.get("xg_per_match"),
                "home_xg_pm": home_stats.get("xg_home_pm"),
                "away_xg_pm": home_stats.get("xg_away_pm"),
            },
            "away": {
                "overall_xg_pm": away_stats.get("xg_per_match"),
                "home_xg_pm": away_stats.get("xg_home_pm"),
                "away_xg_pm": away_stats.get("xg_away_pm"),
            },
        }
        _offeff_league_eff_factor = None

        # [LeagueEff] Scale xG by league-wide efficiency — ONLY when HA is also weak.
        # PL: eff=0.911 + ha=1.006 → apply. La Liga: eff=0.886 + ha=1.526 → skip.
        # xG overestimation is only problematic when combined with broken home advantage.
        from backend.core.ablation import disabled as _abl
        if (match.league not in _CUP_LEAGUES
                and _league_ha_ratio is not None and _league_ha_ratio < 1.10
                and not _abl("league_eff")):
            _lg_eff = self._compute_league_xg_efficiency(
                match.league,
                available_as_of=_availability_cutoff,
            )
            if _lg_eff is not None:
                _offeff_league_eff_factor = float(_lg_eff)
                for _s in (home_stats, away_stats):
                    for _k in ("xg_per_match", "xg_home_pm", "xg_away_pm",
                                "xg_home_last5", "xg_away_last5", "xg_last5"):
                        if _s.get(_k) is not None:
                            _s[_k] = round(float(_s[_k]) * _lg_eff, 3)
                logger.info(
                    f"  [LeagueEff] {match.league}: xG ×{_lg_eff:.3f} "
                    f"(ha_ratio={_league_ha_ratio:.3f}<1.10 → eff scaling enabled)"
                )

        # This private payload is consumed only to persist a future immutable
        # OffEff evaluation row.  It deliberately does not change lambda input,
        # prompt construction, model selection, or market economics.
        for _side, _stats in (("home", home_stats), ("away", away_stats)):
            _stats["_offeff_pit_capture"] = {
                "capture_version": "offeff_pit_capture_v1",
                "overall_xg_pm_pre_leagueeff": _offeff_pre_league_eff[_side]["overall_xg_pm"],
                "venue_xg_pm_pre_leagueeff": _offeff_pre_league_eff[_side][f"{_side}_xg_pm"],
                "league_eff_factor": _offeff_league_eff_factor,
            }

        # 2. Hitung record & streaks dari match history di DB
        logger.info(f"  [2/8] Calculating form & records...")
        _home_history_league = _input_scope.home.competition_key
        _away_history_league = _input_scope.away.competition_key
        _is_nt = bool(match.league and match.league in _NT_COMPETITIONS)
        _home_history = load_scoped_team_history(
            self.db,
            team_name=match.home_team,
            side_scope=_input_scope.home,
            cutoff_at=_history_cutoff,
            venue="home",
            cross_competition_l5=_is_nt,
            exclude_match_id=match.id,
        )
        _away_history = load_scoped_team_history(
            self.db,
            team_name=match.away_team,
            side_scope=_input_scope.away,
            cutoff_at=_history_cutoff,
            venue="away",
            cross_competition_l5=_is_nt,
            exclude_match_id=match.id,
        )
        home_record, away_record = _home_history.record, _away_history.record
        home_streaks, away_streaks = _home_history.streaks, _away_history.streaks
        home_stats.update(_home_history.stats_updates)
        away_stats.update(_away_history.stats_updates)
        home_ah_form, away_ah_form = _home_history.ah_form, _away_history.ah_form
        _home_btts_rate, _away_btts_rate = _home_history.btts_rate, _away_history.btts_rate
        logger.info(
            "       Form[%s/%s] → %s: %s | %s: %s",
            _home_history_league, _away_history_league,
            match.home_team, home_stats.get("form") or "—",
            match.away_team, away_stats.get("form") or "—",
        )

        # Rest days since last match (lintas kompetisi)
        # Bug fix: pakai match.match_date sebagai ref (sebelumnya utcnow → leakage + wrong di backtest)
        home_rest = get_days_since_last_match(match.home_team, match.league, self.db, target_date=match.match_date)
        away_rest = get_days_since_last_match(match.away_team, match.league, self.db, target_date=match.match_date)
        home_stats["rest_days"] = home_rest["days"]
        home_stats["rest_last_competition"] = home_rest["competition"]
        away_stats["rest_days"] = away_rest["days"]
        away_stats["rest_last_competition"] = away_rest["competition"]

        # 4. Standings position
        logger.info(f"  [3/8] Loading standings...")
        # `standings` is a mutable current-state table without an observation
        # timestamp.  It is safe as live context, but cannot be honestly
        # reconstructed for a historical replay, so fail closed there instead
        # of presenting today's table as pre-match information.
        home_standing = self._get_standing(
            match.home_team, _home_history_league,
            season=_input_scope.home.season_key,
            canonical_team_id=match.home_canonical_team_id,
            cutoff_at=_history_cutoff,
            historical_strict=backtest,
        )
        away_standing = self._get_standing(
            match.away_team, _away_history_league,
            season=_input_scope.away.season_key,
            canonical_team_id=match.away_canonical_team_id,
            cutoff_at=_history_cutoff,
            historical_strict=backtest,
        )
        if home_standing:
            home_stats["standing_position"] = home_standing.get("position")
            home_stats["standing_points"] = home_standing.get("points")
        if away_standing:
            away_stats["standing_position"] = away_standing.get("position")
            away_stats["standing_points"] = away_standing.get("points")
        h_pos = home_standing.get("position") if home_standing else "?"
        a_pos = away_standing.get("position") if away_standing else "?"
        logger.info(f"       Rank → {match.home_team}: #{h_pos} | {match.away_team}: #{a_pos}")

        _input_scope_payload = None
        _domestic_cup_strength_shadow = None
        _domestic_cup_match_state_shadow = None
        _domestic_cup_policy_context = None
        _domestic_cup_policy = None
        if _input_scope.domestic_cup:
            _input_scope_payload = _input_scope.to_dict()
            _input_scope_payload["evidence_mode"] = (
                "RECONSTRUCTED" if backtest else "FORWARD_PIT"
            )
            _input_scope_payload["home"]["history_sample_size"] = _home_history.sample_size
            _input_scope_payload["away"]["history_sample_size"] = _away_history.sample_size
            _input_scope_payload["home"]["standing_source"] = (
                home_standing.get("source") if home_standing else None)
            _input_scope_payload["away"]["standing_source"] = (
                away_standing.get("source") if away_standing else None)
            logger.info(
                "       [CupInputScope] home=%s/%s n=%s away=%s/%s n=%s",
                _input_scope.home.scope_source, _home_history_league,
                _input_scope_payload["home"]["history_sample_size"],
                _input_scope.away.scope_source, _away_history_league,
                _input_scope_payload["away"]["history_sample_size"],
            )
            try:
                from backend.core.prediction.domestic_cup_match_state_shadow import (
                    load_match_state_artifact,
                )
                from backend.core.prediction.domestic_cup_strength_shadow import (
                    load_strength_artifact,
                )
                from backend.services.domestic_cup_policy_service import (
                    load_rollout_authority,
                )

                _domestic_cup_policy_context = {
                    "input_scope": _input_scope_payload,
                    "match_state": (
                        _domestic_cup_match_state.to_dict()
                        if _domestic_cup_match_state else {}
                    ),
                    "strength_artifact": load_strength_artifact(),
                    "match_state_artifact": load_match_state_artifact(),
                    "rollout_authority": load_rollout_authority(self.db),
                    "captured_at": _history_cutoff or _now_wib_naive(),
                }
            except Exception as _cup_policy_context_err:
                # A missing ledger/artifact must never grant production
                # authority.  Preserve candidate capture with an empty
                # authority map so the canonical policy fails closed to
                # CONTROL, including during a rolling schema deployment.
                self.db.rollback()
                logger.warning(
                    "       [DomesticCupPolicy] context/authority unavailable; "
                    "CONTROL retained: %s",
                    _cup_policy_context_err,
                )
                try:
                    from backend.core.prediction.domestic_cup_match_state_shadow import (
                        load_match_state_artifact,
                    )
                    from backend.core.prediction.domestic_cup_strength_shadow import (
                        load_strength_artifact,
                    )
                    _domestic_cup_policy_context = {
                        "input_scope": _input_scope_payload,
                        "match_state": (
                            _domestic_cup_match_state.to_dict()
                            if _domestic_cup_match_state else {}
                        ),
                        "strength_artifact": load_strength_artifact(),
                        "match_state_artifact": load_match_state_artifact(),
                        "rollout_authority": {},
                        "captured_at": _history_cutoff or _now_wib_naive(),
                    }
                except Exception:
                    _domestic_cup_policy_context = None

        # NT: liga standings kosong ("#?") → surface FIFA ranking sebagai gantinya
        # (data ada di fifa_ranking_service tapi dulu tak pernah dilog di flow).
        if match.league in _NT_COMPETITIONS:
            try:
                from backend.services.fifa_ranking_service import build_match_fifa_ranking_summary
                _fr = build_match_fifa_ranking_summary(self.db, match_id)
                if _fr:
                    # stash utk prompt LLM (konteks lunak NT) — BUKAN input λ
                    home_stats["fifa_ranking"] = _fr
                    _h, _a = _fr.get("home", {}), _fr.get("away", {})
                    logger.info(
                        f"       FIFA Rank → {match.home_team}: #{_h.get('rank')} ({_h.get('points')}pts) | "
                        f"{match.away_team}: #{_a.get('rank')} ({_a.get('points')}pts) | "
                        f"gap={_fr.get('ranking_gap')} pts_gap={_fr.get('points_gap')}"
                    )
                else:
                    logger.info(f"       FIFA Rank → tidak tersedia (perlu canonical team id + data FotMob)")
            except Exception as _fr_e:
                logger.warning(f"       FIFA Rank load failed (non-critical): {_fr_e}")

        # 3b. Opponent-adjusted lambda (Dixon-Coles style). Canonical source
        # arbitration cannot use the mutable legacy TeamStats league baseline:
        # its provider is unknown and would contaminate the selected source.
        _opponent_adjustment_reason = None
        if _input_scope.domestic_cup:
            # A single cup-wide baseline cannot normalize defenses that came
            # from two different league pyramids.  Phase 2 captures the
            # counterfactual in shadow; production stays on its prior raw path.
            adj_h, adj_a = None, None
            _opponent_adjustment_reason = "DOMESTIC_CUP_PARENT_BASELINE_SHADOW_ONLY"
            if _input_scope_payload is not None:
                _input_scope_payload["opponent_xga_adjustment"] = {
                    "production_effect": "NONE",
                    "reason_code": _opponent_adjustment_reason,
                }
            logger.info("       [CupInputScope] opponent-xGA league adjustment → shadow only")
        else:
            adj_h, adj_a = self._compute_adjusted_lambdas_for_source_context(
                home_stats,
                away_stats,
                match.league,
                _source_arbitration,
                available_as_of=_availability_cutoff,
            )
        if _source_arbitration and _source_arbitration.production_selected:
            logger.info(
                "       [SourceArbitration] legacy league-average lambda "
                "adjustment disabled pending same-provider PIT reference"
            )
        from backend.core.ablation import disabled as _abl_adj
        # Preserve the exact venue-xGA lineage used by the opponent adjustment.
        # The marker is consumed later by BTTS ownership policy; it is not a new
        # lambda input and must not be inferred from mere key presence.
        _xga_lineage = (
            (home_stats, "home", "xga_home_pm", "away", adj_a),
            (away_stats, "away", "xga_away_pm", "home", adj_h),
        )
        for _stats, _side, _key, _target, _adjusted_target_lambda in _xga_lineage:
            _value = _stats.get(_key)
            _stats["_xga_upstream_lambda"] = {
                "xga_signal_available": _value is not None,
                # A bool is recorded only if a PIT layer supplied one.  Do not
                # manufacture provenance for legacy TeamStats rows.
                "xga_signal_pit_valid": _stats.get("xga_signal_pit_valid"),
                "xga_consumed_upstream_lambda": bool(
                    _adjusted_target_lambda is not None and not _abl_adj("adj_lambda")
                ),
                "xga_upstream_source": f"team_stats.{_key}@{_stats.get('stats_source') or match.league}",
                "xga_upstream_value": _value,
                "xga_upstream_transform": "opponent_xga_venue_ratio_blend_65pct_cap_20pct",
                "xga_affects_lambda": _target,
                "xga_owner_reason": (
                    "OPPONENT_XGA_ADJUSTMENT_APPLIED"
                    if _adjusted_target_lambda is not None and not _abl_adj("adj_lambda")
                    else "OPPONENT_XGA_ADJUSTMENT_UNAVAILABLE"
                ),
            }
        if adj_h is not None and not _abl_adj("adj_lambda"):
            home_stats["adj_lambda"] = adj_h
            away_stats["adj_lambda"] = adj_a
            raw_h = _first_not_none(
                home_stats.get("xg_home_last5"),
                home_stats.get("xg_home_pm"),
                home_stats.get("xg_per_match"),
            )
            raw_a = _first_not_none(
                away_stats.get("xg_away_last5"),
                away_stats.get("xg_away_pm"),
                away_stats.get("xg_per_match"),
            )
            logger.info(
                f"       λ adj → {match.home_team}: {raw_h}→{adj_h} | {match.away_team}: {raw_a}→{adj_a}"
            )

        # 3c. DC team-ratings λ (MLE penuh att×def×home, cutoff=match_date → leak-free).
        # Liga domestik saja (cup/NT: sample campur divisi / lintas-konfederasi).
        # llm_service mem-blend dengan bobot dc_ratings.DC_RATINGS_WEIGHT (0 = off).
        try:
            from backend.core.math import dc_ratings as _dcr
            # Bobot efektif: per-request (dc_w) > global default. Disimpan di stats dict
            # → llm_service blend pakai nilai INI, bukan global at-blend-time — eksperimen
            # sweep tidak bocor ke predict produksi yang concurrent (audit #2).
            _eff_dc_w = dc_w if dc_w is not None else _dcr.DC_RATINGS_WEIGHT
            if _eff_dc_w > 0 and match.match_date and match.league not in _CUP_LEAGUES:
                _dcres = _dcr.get_dc_lambdas(
                    self.db, match.league, match.home_team, match.away_team, match.match_date
                )
                if _dcres:
                    home_stats["dc_lambda"], away_stats["dc_lambda"] = _dcres[0], _dcres[1]
                    home_stats["dc_apps"] = _dcres[2].get("apps", {}).get(match.home_team, 0)
                    away_stats["dc_apps"] = _dcres[2].get("apps", {}).get(match.away_team, 0)
                    home_stats["dc_blend_w"] = away_stats["dc_blend_w"] = _eff_dc_w
                    home_stats["dc_source"] = "league"
                    logger.info(
                        f"       λ DC-ratings → {match.home_team}: {_dcres[0]} | "
                        f"{match.away_team}: {_dcres[1]} "
                        f"(n={_dcres[2]['n_matches']}, HA={_dcres[2]['home_adv']}, w={_eff_dc_w})"
                    )
        except Exception as _e:
            logger.warning(f"       DC-ratings skipped (non-critical): {_e}")

        # 3c-NT. DC team-ratings NT (opponent-adjusted lintas-konfederasi). NT
        # di-skip jalur liga (di _CUP_LEAGUES) → jalur terpisah dgn pool NT.
        # Fix bias strength-of-schedule (Fase 1-4): koreksi lawan + neutral-venue.
        # blend pakai DC_NT_WEIGHT (default 0.75, blend-sweep PIT). Leak-free cutoff.
        try:
            from backend.core.math import dc_ratings_nt as _dcnt
            _eff_nt_w = _dcnt.DC_NT_WEIGHT
            if (_eff_nt_w > 0 and match.match_date
                    and match.league in _NT_COMPETITIONS
                    and not home_stats.get("dc_lambda")):   # jangan timpa jalur liga
                _ntres = _dcnt.get_nt_lambdas(
                    self.db, match.home_team, match.away_team,
                    match.match_date, match.league
                )
                if _ntres:
                    home_stats["dc_lambda"], away_stats["dc_lambda"] = _ntres[0], _ntres[1]
                    home_stats["dc_blend_w"] = away_stats["dc_blend_w"] = _eff_nt_w
                    home_stats["dc_source"] = "nt"   # gate hilir: NT x-confed override (market_service)
                    _nm = _ntres[2]
                    logger.info(
                        f"       λ DC-NT → {match.home_team}: {_ntres[0]} | "
                        f"{match.away_team}: {_ntres[1]} (n={_nm['n_matches']}, "
                        f"neutral={_nm['is_neutral']}, apps={_nm['home_apps']}/"
                        f"{_nm['away_apps']}, w={_eff_nt_w})"
                    )
                    # breakdown: KENAPA λ begini (rating att/def + konfederasi).
                    # mis. 15769: USA(CONCACAF) att/def < Paraguay(CONMEBOL) → λ flip
                    # ke Paraguay walau gol mentah USA lebih tinggi (opponent-adjustment).
                    logger.info(
                        f"       └ DC-NT rating: {match.home_team}[{_nm['home_conf']}]"
                        f" att/def={_nm['home_rating']} (apps={_nm['home_apps']}) | "
                        f"{match.away_team}[{_nm['away_conf']}] att/def={_nm['away_rating']} "
                        f"(apps={_nm['away_apps']}) | μ={_nm['mu']} HA={_nm['home_adv']}"
                    )
        except Exception as _e:
            logger.warning(f"       DC-NT skipped (non-critical): {_e}")

        # 3d. [AdjSkip-DC] Saat DC-ratings λ aktif, ganti NILAI adj_lambda (opponent-
        # adjust NAIF: raw × xGA-lawan/avg, blend 65%, cap ±20%) dengan raw venue λ —
        # dobel opponent-adjustment redundant & terbukti sumber ~52% bias supremacy
        # away-favorite (ablation PIT paired 2026-07-17: deep-away margin-bias
        # +0.609→+0.295 undiluted; DC MLE = versi benar dari koreksi yang sama).
        # KEY dipertahankan (bukan del) — adj_lambda adalah carrier semua hook λ
        # hilir (missing-player/rest/DVI/IBQ/player-module/lineup-blend) yang guard
        # `"adj_lambda" in stats`; hanya faktor lawan yang dilepas. OffEff tetap
        # ter-skip (konsisten perilaku sebelumnya — re-aktivasi = perubahan tak
        # tervalidasi). Kill-switch: env ADJ_LAMBDA_SKIP_WITH_DC=false.
        # ADJ_LAMBDA_SKIP_SIDES: "both" | "away" — varian asimetris "away" hanya
        # melepas faktor di λ_away (kalibrasi menunjukkan boost λ_home justru sehat:
        # deep-home mbias −0.03 DENGAN adj vs +0.08 tanpa; yang rusak spesifik boost
        # λ_away — deep-away mbias +0.36 dengan vs +0.25 tanpa).
        if (home_stats.get("dc_lambda") is not None and home_stats.get("adj_lambda") is not None
                and os.getenv("ADJ_LAMBDA_SKIP_WITH_DC", "true").lower() in ("1", "true", "yes")):
            _skip_sides = os.getenv("ADJ_LAMBDA_SKIP_SIDES", "both").lower()
            _raw_h = float(_first_not_none(
                home_stats.get("xg_home_pm"),
                home_stats.get("xg_per_match"),
                1.3,
            ))
            _raw_a = float(_first_not_none(
                away_stats.get("xg_away_pm"),
                away_stats.get("xg_per_match"),
                1.3,
            ))
            _pre_h, _pre_a = home_stats["adj_lambda"], away_stats["adj_lambda"]
            if _skip_sides in ("both", "home"):
                home_stats["adj_lambda"] = _raw_h
                home_stats["_ou_adj_skip_raw"] = True
            if _skip_sides in ("both", "away"):
                away_stats["adj_lambda"] = _raw_a
                away_stats["_ou_adj_skip_raw"] = True
            logger.info(
                f"       [AdjSkip-DC:{_skip_sides}] adj_λ {_pre_h}/{_pre_a} → "
                f"{home_stats['adj_lambda']}/{away_stats['adj_lambda']} "
                f"(DC w={home_stats.get('dc_blend_w')} aktif — naive opponent-adjust "
                f"dilepas, redundant dgn DC MLE)"
            )
            home_stats["adj_skipped_dc"] = away_stats["adj_skipped_dc"] = True
            # The direct opponent-xGA lambda effect was explicitly replaced by
            # raw venue lambdas.  Preserve that fact rather than claiming a
            # signal was still consumed after the override.
            for _stats in (home_stats, away_stats):
                _lineage = _stats.get("_xga_upstream_lambda") or {}
                _lineage.update({
                    "xga_consumed_upstream_lambda": False,
                    "xga_owner_reason": "OPPONENT_XGA_ADJUSTMENT_OVERRIDDEN_BY_DC",
                })
                _stats["_xga_upstream_lambda"] = _lineage

        # 5. Ambil H2H
        logger.info(f"  [4/8] Loading H2H...")
        h2h = self._get_h2h(match.home_team, match.away_team, cutoff_at=_history_cutoff)
        logger.info(f"       H2H → {len(h2h)} matches found")

        # [Cup-D] Detect first leg / aggregate untuk two-legged cup ties
        cup_context = None
        if _uefa_code:
            # UEFA has its own provider-neutral state.  Never feed it through
            # the legacy domestic/continental 21-day proximity heuristic.
            if _uefa_competition_state is not None:
                logger.info(
                    "  [UEFA-State] stage=%s round=%s format=%s leg=%s tie=%s status=%s",
                    _uefa_competition_state.stage_code,
                    _uefa_competition_state.round_code,
                    _uefa_competition_state.match_format,
                    _uefa_competition_state.leg_number,
                    _uefa_competition_state.tie_id,
                    _uefa_competition_state.resolution_status,
                )
            else:
                logger.info("  [UEFA-State] unavailable — generic UEFA only")
        elif _competition_context is not None:
            from backend.services.match_competition_context import build_prediction_cup_context
            cup_context = build_prediction_cup_context(self.db, match, _competition_context)
            _first_leg = (cup_context or {}).get("first_leg")
            _aggregate = (cup_context or {}).get("aggregate")
            if _first_leg and _aggregate:
                logger.info(
                    "  [Cup-D] Canonical leg 2: %s %s-%s %s (leader=%s)",
                    _first_leg["home_team"], _first_leg["home_score"],
                    _first_leg["away_score"], _first_leg["away_team"],
                    _aggregate["leader"],
                )
            else:
                logger.info(
                    "  [Cup-D] Canonical format=%s leg=%s single=%s evidence=%s",
                    _competition_context.tie_format,
                    _competition_context.leg_number,
                    (cup_context or {}).get("single_match"),
                    _competition_context.provenance.get(
                        "match_metadata_evidence_mode", "FORWARD_PIT",
                    ),
                )
        elif match.league in _CUP_LEAGUES:
            from sqlalchemy import or_ as _or
            _UEFA_CUPS = {
                "Champions League", "Europa League", "Conference League",
                "CONMEBOL Libertadores", "CONMEBOL Sudamericana",
                "AFC Champions League Elite", "Concacaf Champions Cup",
            }
            _cutoff = match.match_date - timedelta(days=21)
            _first_leg = (
                self.db.query(Match)
                .filter(
                    Match.league == match.league,
                    Match.status == "finished",
                    Match.match_date >= _cutoff,
                    Match.match_date < match.match_date,
                    Match.id != match.id,
                    _or(
                        (Match.home_team == match.away_team) & (Match.away_team == match.home_team),
                        (Match.home_team == match.home_team) & (Match.away_team == match.away_team),
                    )
                )
                .order_by(Match.match_date.desc())
                .first()
            )
            _aggregate = None
            if _first_leg and _first_leg.home_score is not None:
                if _first_leg.home_team == match.home_team:
                    _home_agg1, _away_agg1 = _first_leg.home_score, _first_leg.away_score
                else:
                    _home_agg1, _away_agg1 = _first_leg.away_score, _first_leg.home_score
                _aggregate = {
                    "home_agg_leg1": _home_agg1,
                    "away_agg_leg1": _away_agg1,
                    "leader": "home" if _home_agg1 > _away_agg1 else ("away" if _away_agg1 > _home_agg1 else "level"),
                }
            from backend.core.config import _SINGLE_MATCH_COMPETITIONS
            cup_context = {
                "competition_type": "uefa" if match.league in _UEFA_CUPS else "domestic",
                "single_match": match.league in _SINGLE_MATCH_COMPETITIONS,
                "first_leg": {
                    "home_team": _first_leg.home_team,
                    "away_team": _first_leg.away_team,
                    "home_score": _first_leg.home_score,
                    "away_score": _first_leg.away_score,
                    "date": _first_leg.match_date.strftime("%d %b %Y") if _first_leg.match_date else "",
                } if _first_leg else None,
                "aggregate": _aggregate,
            }
            if _first_leg and _aggregate:
                logger.info(
                    f"  [Cup-D] Leg 2 detected: {_first_leg.home_team} {_first_leg.home_score}-{_first_leg.away_score} {_first_leg.away_team}"
                    f" → agg {match.home_team} {_aggregate['home_agg_leg1']}-{_aggregate['away_agg_leg1']} {match.away_team}"
                    f" (leader={_aggregate['leader']})"
                )
            else:
                logger.info(f"  [Cup-D] No first leg found — likely leg 1 or domestic single-match cup")

        # 6. Odds 1xBet adalah prasyarat pre-prediction yang dimiliki scrape job
        # / endpoint refresh. Prediction wajib read-only terhadap `match_odds`:
        # jangan fetch diam-diam di sini karena ia dapat mengganti snapshot yang
        # sudah dikunci untuk keputusan dan membuat urutan scrape→predict kabur.
        existing_odds = self.db.query(MatchOdds).filter(MatchOdds.match_id == match_id).first()
        if existing_odds and backtest:
            # MatchOdds timestamps are UTC-naive whereas Match.match_date is
            # WIB-naive. `_kickoff_availability` is the already-normalised UTC
            # cutoff built above.  This admits only a quote we can prove was
            # observed pre-kickoff; later closing/post-event quotes stay out of
            # a historical prediction.
            market_odds = odds_service.get_odds_summary(
                match_id,
                self.db,
                as_of=_kickoff_availability,
            )
            logger.info(
                "  [5/8] Backtest mode — PIT odds %s",
                "found" if market_odds else "unavailable",
            )
        elif existing_odds:
            logger.info("  [5/8] Membaca snapshot odds pra-prediksi dari DB (tanpa fetch)")
            market_odds = odds_service.get_odds_summary(match_id, self.db)
        elif backtest:
            logger.info("  [5/8] Backtest mode — snapshot odds pra-prediksi tidak tersedia")
            market_odds = None
        else:
            logger.info(
                "  [5/8] Snapshot odds pra-prediksi belum tersedia — "
                "prediction lanjut tanpa odds; refresh 1xBet harus dilakukan sebelum predict"
            )
            market_odds = None

        # 7. Load lineup dari Sofascore (jika sudah discrape)
        logger.info(f"  [6/8] Loading lineup...")
        home_lineup, away_lineup = None, None
        _lineup_src = None
        try:
            # FotMob DULU: lineup di sistem ini FotMob-only. `match_lineups` (Sofascore)
            # berhenti diisi lineup asli — terukur 2026-08-05: Agustus 0 baris
            # ber-starting vs 657 STUB (stub = `sofascore_event_id` dari odds-resolve).
            # Membaca legacy lebih dulu berarti 111 match (17 UPCOMING) ber-lineup
            # ter-scrape tak pernah terlihat pipeline. Legacy DIPERTAHANKAN sebagai
            # fallback karena match historis (Mar 2026: 1.309 baris asli) masih
            # memakainya — dibutuhkan backtest/replay PIT.
            from backend.services.fotmob_lineup_service import load_prediction_lineup
            home_lineup, away_lineup = load_prediction_lineup(
                self.db, match_id, as_of=_availability_cutoff,
            )
            if home_lineup or away_lineup:
                _lineup_src = "fotmob"

            if not (home_lineup or away_lineup):
                lineup_row = self.db.query(MatchLineup).filter(
                    MatchLineup.match_id == match_id,
                    MatchLineup.scraped_at.isnot(None),
                    MatchLineup.scraped_at <= _availability_cutoff,
                ).first()
                if lineup_row:
                    home_lineup, away_lineup = _legacy_lineup_context(lineup_row)
                if home_lineup or away_lineup:
                    _lineup_src = "sofascore_legacy"

            if home_lineup or away_lineup:
                _h = home_lineup or {"formation": None, "missing": []}
                _a = away_lineup or {"formation": None, "missing": []}
                logger.info(
                    f"       Lineup [{_lineup_src}] → {match.home_team} [{_h.get('formation')}] "
                    f"absen={len(_h.get('missing') or [])} | "
                    f"{match.away_team} [{_a.get('formation')}] absen={len(_a.get('missing') or [])}"
                )
            else:
                logger.info(f"       Lineup → not available")
        except Exception as e:
            logger.warning(f"       Lineup load failed (non-critical): {e}")

        # Canonical absence identity is established once, before either lambda
        # path sees the events.  Match + canonical team + player ID is preferred;
        # normalized name is used only when no ID exists.  Both paths consume
        # this same deduplicated list.
        _home_missing: list[dict] = []
        _away_missing: list[dict] = []
        try:
            from backend.core.prediction.absence_ownership import canonicalize_absence_events
            _home_missing = canonicalize_absence_events(
                (home_lineup or {}).get("missing") or [],
                match_id=match.id,
                team_id=match.home_canonical_team_id or match.home_team,
                default_source=_lineup_src or "unknown",
            )
            _away_missing = canonicalize_absence_events(
                (away_lineup or {}).get("missing") or [],
                match_id=match.id,
                team_id=match.away_canonical_team_id or match.away_team,
                default_source=_lineup_src or "unknown",
            )
            if home_lineup is not None:
                home_lineup["missing"] = _home_missing
            if away_lineup is not None:
                away_lineup["missing"] = _away_missing
        except Exception as e:
            # Identity failure must fail closed for absence lambda influence.
            # Lineup remains available for display, but neither adjustment gets
            # unowned raw events.
            _home_missing = []
            _away_missing = []
            logger.error("       [AbsenceOwnership] canonicalization failed; lambda effects disabled: %s", e)

        # 8b. Load player stats — ID-first (fotmob_player_id), name-fallback only when ID unavailable.
        #     FotmobMatchLineupPlayer punya fotmob_player_id → join ke PlayerStats by ID.
        #     Legacy MatchLineup (Sofascore) hanya simpan nama → fallback name-join.
        logger.info(f"  [7/8] Loading player stats & features...")
        home_players, away_players = None, None
        home_bench_players, away_bench_players = None, None
        _player_join_report: dict = {}   # untuk snapshot
        # FAST_PREDICT: skip enrichment pemain (join name-fuzzy ke PlayerStats fotmob
        # = ~83% wall-time, dan player_module masih report-only / λ capped ±0.05).
        # Untuk iterasi debug pipeline; produksi biarkan default (unset). Skip ini
        # men-nonaktifkan player_module + lineup-xG + missing-player adj.
        _fast_predict = os.getenv("FAST_PREDICT", "").lower() in ("1", "true", "yes")
        try:
            # Pakai lineup yang SUDAH di-resolve di langkah [6/8] (FotMob → legacy),
            # bukan query ulang `MatchLineup`. Dulu blok ini punya sumber KEDUA yang
            # berbeda dari yang dipakai prompt, sehingga untuk match ber-lineup FotMob
            # (111 match, 17 upcoming) `lineup_row` None → SELURUH enrichment pemain
            # ter-skip: Player Module tanpa XI, lineup-xG mati, gate absensi nol.
            # Dua sumber kebenaran untuk hal yang sama = kelas bug yang berulang di
            # repo ini; sekarang satu jalur.
            if (home_lineup or away_lineup) and not _fast_predict:
                home_starting = (home_lineup or {}).get("starting") or []
                away_starting = (away_lineup or {}).get("starting") or []
                home_missing  = _home_missing
                away_missing  = _away_missing
                home_bench    = (home_lineup or {}).get("bench")    or []
                away_bench    = (away_lineup or {}).get("bench")    or []

                # Coba ID-first via FotmobMatchLineupPlayer
                home_players, h_pj = self._join_lineup_player_stats_id_first(
                    home_starting, home_missing, match.home_team, match_id, "home",
                    as_of=_availability_cutoff)
                away_players, a_pj = self._join_lineup_player_stats_id_first(
                    away_starting, away_missing, match.away_team, match_id, "away",
                    as_of=_availability_cutoff)
                home_bench_players, _ = self._join_lineup_player_stats_id_first(
                    [], home_bench, match.home_team, match_id, "home",
                    nonstarting_role="substitute",
                    as_of=_availability_cutoff) if home_bench else (None, {})
                away_bench_players, _ = self._join_lineup_player_stats_id_first(
                    [], away_bench, match.away_team, match_id, "away",
                    nonstarting_role="substitute",
                    as_of=_availability_cutoff) if away_bench else (None, {})

                # Aggregate join report for snapshot
                _player_join_report = {
                    "mode": "id_first",
                    "lineup_players": (len(home_starting) + len(home_missing)
                                       + len(away_starting) + len(away_missing)),
                    "joined_by_id": h_pj.get("joined_by_id", 0) + a_pj.get("joined_by_id", 0),
                    "joined_by_name_fallback": (h_pj.get("joined_by_name_fallback", 0)
                                                + a_pj.get("joined_by_name_fallback", 0)),
                    "missing_count": h_pj.get("missing_count", 0) + a_pj.get("missing_count", 0),
                    "missing": h_pj.get("missing", []) + a_pj.get("missing", []),
                }

                _mode = "id_first"
                if home_players:
                    logger.info(
                        f"       Player stats → {match.home_team}: {len(home_players)} pemain "
                        f"(id={h_pj.get('joined_by_id',0)} name={h_pj.get('joined_by_name_fallback',0)})"
                        + (f" +{len(home_bench_players)} bench" if home_bench_players else ""))
                if away_players:
                    logger.info(
                        f"       Player stats → {match.away_team}: {len(away_players)} pemain "
                        f"(id={a_pj.get('joined_by_id',0)} name={a_pj.get('joined_by_name_fallback',0)})")
        except Exception as e:
            logger.warning(f"       Player stats load failed (non-critical): {e}")

        # 8c. Lineup-xG blend ke adj_lambda — FotMob-only, DI-GATE (audit 2026-06-14).
        # Blend ini TAK PERNAH jalan di korpus historis (namespace id Sofascore-lineup
        # vs WhoScored-stats; max 1 pemain ke-match) & BELUM tervalidasi → aktivasi
        # pertama (via name-join + FotMob) HARUS aman. Gate cegah noise dari XI-tebakan/
        # data sparse:
        #   - ≥10 starter ter-join (XI hampir penuh, bukan parsial),
        #   - ≥8 starter ber-xG RELIABEL (appearances≥3) — otomatis nge-skip musim WC
        #     (xg_pg=None) & liga tanpa xG.
        # Proyeksi = Σ xG/90 starter reliabel (konservatif, no extrapolasi → cenderung
        # under, aman). Bobot env-tunable, default KONSERVATIF 0.15 (turun dari 0.30 yg
        # tak pernah teruji). Net-positif belum terbukti → validasi forward-PIT (snapshot
        # pre-KO leak-free). Catatan: gate "confirmed vs predicted lineup" belum bisa —
        # MatchLineup tak simpan lineup_type (TODO: simpan dari fotmob_match).
        # Tahap 1 (2026-06-14): blend MENTAH dimatikan (default 0). Uji leak-free n=9
        # → raw Σ xg double-count team-xG → MAE naik. Diganti player_module (delta-vs-
        # baseline) yg λ-nya BELUM diaktifkan (report-only). Set BLEND_LINEUP>0 hanya
        # utk eksperimen lama.
        BLEND_LINEUP   = float(os.getenv("BLEND_LINEUP", "0"))
        _MIN_STARTERS  = 10
        _MIN_RELIABLE  = 8
        _RELIABLE_APP  = 3
        try:
            from backend.core.formatters.lineup import _compute_player_team_metrics
            for side, players, stats, label in [
                ("home", home_players, home_stats, match.home_team),
                ("away", away_players, away_stats, match.away_team),
            ]:
                if not players:
                    continue
                venue = side  # "home" or "away"
                starters = [p for p in players if p.get("is_starting")]
                if not starters:
                    continue
                metrics = _compute_player_team_metrics(starters, venue)
                stats.update(metrics)   # tetap → dipakai prompt LLM
                populated = [k.replace("lineup_", "") for k, v in metrics.items() if v is not None]
                logger.info(f"       LineupMetrics → {label} ({venue}) [{len(starters)} starters]: {', '.join(populated) or 'none'}")

                if "adj_lambda" not in stats:
                    continue
                # Gate aktivasi blend
                xgs = [float(p["xg_pg"]) for p in starters
                       if p.get("xg_pg") is not None and (p.get("appearances") or 0) >= _RELIABLE_APP]
                n_rel = len(xgs)
                if len(starters) < _MIN_STARTERS or n_rel < _MIN_RELIABLE:
                    logger.info(f"       Lineup xG blend SKIP → {label} ({venue}): "
                                f"starters={len(starters)} reliable_xg={n_rel} "
                                f"(butuh ≥{_MIN_STARTERS}/≥{_MIN_RELIABLE}) — gate")
                    continue
                proj = round(sum(xgs), 3)   # Σ xG/90 starter reliabel
                xg_diff = metrics.get("lineup_xg_diff") or 0.0
                if xg_diff > 2:
                    reg = max(0.92, 1 - (xg_diff - 2) * 0.015)
                elif xg_diff < -2:
                    reg = min(1.04, 1 + (-xg_diff - 2) * 0.01)
                else:
                    reg = 1.0
                blended = round((1 - BLEND_LINEUP) * stats["adj_lambda"] + BLEND_LINEUP * (proj * reg), 3)
                stats["adj_lambda"] = max(0.3, min(4.5, blended))
                logger.info(
                    f"       Lineup xG blend → {label} ({venue}): adj_λ={stats['adj_lambda']} "
                    f"(proj={proj} dari {n_rel} reliabel, w={BLEND_LINEUP}, reg={reg:.3f}, xg_diff={xg_diff:.2f})"
                )
        except Exception as e:
            logger.warning(f"       Lineup xG blend failed (non-critical): {e}")

        # 8d is intentionally deferred until after player-module status and
        # selected variant are known.  Applying legacy here used to make it
        # impossible to suppress the same event when player-module full later
        # injected it too.

        # 8e. Player module (TAHAP 1, report-only — λ TIDAK disentuh). Delta-vs-baseline
        # (XI hari ini vs normal-XI tim), missing-loss, coverage. Output auditable utk
        # prompt/log + persistensi → validasi forward (Tahap 2 baru aktifkan ke λ).
        player_module = None
        try:
            if home_players or away_players:
                from backend.core.math.player_module import compute_player_module
                _h_sq = self.db.query(PlayerStats).filter(
                    PlayerStats.source == "fotmob",
                    PlayerStats.team_name == match.home_team,
                    PlayerStats.scraped_at.isnot(None),
                    PlayerStats.scraped_at <= _availability_cutoff,
                ).all()
                _a_sq = self.db.query(PlayerStats).filter(
                    PlayerStats.source == "fotmob",
                    PlayerStats.team_name == match.away_team,
                    PlayerStats.scraped_at.isnot(None),
                    PlayerStats.scraped_at <= _availability_cutoff,
                ).all()
                player_module = compute_player_module(
                    match.home_team, match.away_team, home_players, away_players, _h_sq, _a_sq,
                    home_bench_players=home_bench_players, away_bench_players=away_bench_players,
                    # cutoff = kickoff → fitur match-log FotMob (expected-minutes &
                    # form) hanya melihat laga SEBELUM match ini. Tanpa argumen ini
                    # seluruh jalur match-log mati (fail-closed, bukan log penuh).
                    cutoff=match.match_date, match_league=match.league)
                # base λ (post-DC, PRE player-module) → snapshot self-contained utk harness #9
                player_module["base_lambda"] = {
                    "home": home_stats.get("adj_lambda"), "away": away_stats.get("adj_lambda")}
                _h, _a = player_module["home"], player_module["away"]
                logger.info(
                    f"       [PlayerModule] H[{_h['status']}] att_δz={_h['att_delta_z']} "
                    f"miss_att={_h['missing_att_loss']} miss_def={_h['missing_def_loss']} "
                    f"gk_abs={_h['gk_absence_flag']} cov={_h['coverage_score']} "
                    f"mult={_h['player_lambda_multiplier']} | "
                    f"A[{_a['status']}] att_δz={_a['att_delta_z']} "
                    f"miss_att={_a['missing_att_loss']} miss_def={_a['missing_def_loss']} "
                    f"gk_abs={_a['gk_absence_flag']} cov={_a['coverage_score']} "
                    f"mult={_a['player_lambda_multiplier']}")
                for _r in player_module["player_module_reasons"]:
                    logger.info(f"       [PlayerModule]   • {_r}")
                # Persist snapshot (forward validation) — hanya saat persist
                # Persist DIPINDAH ke setelah 8f (biar snapshot memuat variant terpilih +
                # lambda_applied + production_with_player/shadow_without_player).
        except Exception as e:
            logger.warning(f"       Player module failed (non-critical): {e}")

        # 8f. Resolve absence ownership, then apply exactly one owner per event.
        # Player-module mode/status must be known before legacy is allowed to
        # touch lambda; that sequencing is the core P1-A invariant.
        _pm_mode = os.getenv("PLAYER_MODULE_MODE", "full").lower()
        _pm_killed = float(os.getenv("PLAYER_MODULE_LAMBDA", "1")) <= 0 or _pm_mode == "off"
        _pm_cap_requested = abs(float(os.getenv("PLAYER_MODULE_CAP", "0.05")))
        from backend.core.prediction.absence_ownership import (
            PLAYER_MODULE_HARD_CAP,
            PLAYER_MODULE_OWNER,
            assign_absence_ownership,
            assert_owner_policy_cap,
        )
        _pm_cap = min(_pm_cap_requested, PLAYER_MODULE_HARD_CAP)
        if _pm_cap_requested > PLAYER_MODULE_HARD_CAP:
            logger.error(
                "       [AbsenceOwnership] PLAYER_MODULE_CAP %.3f exceeds hard owner cap; clamped to %.3f",
                _pm_cap_requested, PLAYER_MODULE_HARD_CAP,
            )
        _variant_key = {"missing_only": "missing_only", "lineup_only": "lineup_delta",
                        "full": "full_player_module"}.get(_pm_mode)
        _apply = (
            player_module is not None
            and not _pm_killed
            and _pm_mode not in ("prompt_only", "shadow")
            and _variant_key is not None
        )
        _pm_missing_effect_enabled = bool(_apply and _variant_key in ("missing_only", "full_player_module"))
        _absence_ownership = {
            "policy_version": "absence_lambda_owner_v1",
            "match_id": match.id,
            "home": assign_absence_ownership(
                _home_missing,
                player_module_report=(player_module or {}).get("home"),
                player_module_missing_effect_enabled=_pm_missing_effect_enabled,
            ),
            "away": assign_absence_ownership(
                _away_missing,
                player_module_report=(player_module or {}).get("away"),
                player_module_missing_effect_enabled=_pm_missing_effect_enabled,
            ),
        }
        if home_lineup is not None:
            home_lineup["missing"] = _absence_ownership["home"]
        if away_lineup is not None:
            away_lineup["missing"] = _absence_ownership["away"]

        try:
            if _absence_ownership["home"] or _absence_ownership["away"]:
                self._apply_missing_player_adjustment(
                    home_stats, away_stats,
                    _absence_ownership["home"], _absence_ownership["away"],
                    match.home_team, match.away_team,
                )
        except Exception as e:
            logger.warning(f"       Missing player legacy fallback failed (non-critical): {e}")

        # Apply player-module multiplier — CONDITIONAL per-team + MODE.
        # Hanya tim ACTIVE (coverage≥75% + reliability≥0.5 + ≥4 data serang) yang λ-nya
        # dimodifikasi. Cap env PLAYER_MODULE_CAP (default 0.05). Kill-switch env
        # PLAYER_MODULE_LAMBDA (legacy: 0=off). PLAYER_MODULE_MODE pilih varian yg diterapkan:
        #   off/prompt_only/shadow → tidak inject; missing_only/lineup_only/full → varian terkait.
        # Variant disimpan utk snapshot (production_with_player vs shadow_without_player).
        if player_module:
            try:
                player_module["player_module_mode"] = _pm_mode
                player_module["player_module_cap"] = _pm_cap
                player_module["absence_ownership"] = _absence_ownership
                applied = []
                skipped = []
                for side, stats in (("home", home_stats), ("away", away_stats)):
                    sv = (player_module[side].get("shadow_variants") or {})
                    _full_mult = player_module[f"{side}_player_lambda_multiplier"]
                    _chosen = sv.get(_variant_key, _full_mult) if _variant_key else 1.0
                    _chosen = round(max(1 - _pm_cap, min(1 + _pm_cap, _chosen)), 4)   # env cap
                    assert_owner_policy_cap(
                        PLAYER_MODULE_OWNER, _chosen, configured_cap=_pm_cap,
                    )
                    player_module[side]["production_with_player"] = _chosen
                    player_module[side]["shadow_without_player"] = 1.0
                    injection = _apply_player_module_lambda(
                        stats, side, _chosen, apply_enabled=_apply,
                        status=player_module[side].get("status"))
                    player_module[side]['lambda_injection'] = injection
                    if injection['applied']:
                        player_module["lambda_applied"][side] = True
                        player_module['base_lambda'][side] = injection['before']
                        applied.append(f"{side}×{_chosen}({_variant_key}, source={injection['source']})")
                    else:
                        skipped.append(f"{side}:{','.join(injection['reasons'])}")

                # Do not invent a per-player share of the nonlinear aggregate
                # multiplier.  Persist each recognized component plus the exact
                # selected side multipliers/cap that were actually applied.
                for absence_side in ("home", "away"):
                    for event in _absence_ownership[absence_side]:
                        if event.get("lambda_owner") != PLAYER_MODULE_OWNER:
                            continue
                        component = event.get("player_module_component") or {}
                        event["applied_effect"] = {
                            "effect_type": "PLAYER_MODULE_AGGREGATE_COMPONENT",
                            "missing_att_component": component.get("missing_att_component"),
                            "missing_def_component": component.get("missing_def_component"),
                            "gk_absence_component": component.get("gk_absence_component"),
                            "home_multiplier": (
                                player_module["home"].get("production_with_player")
                                if player_module["lambda_applied"].get("home") else 1.0
                            ),
                            "away_multiplier": (
                                player_module["away"].get("production_with_player")
                                if player_module["lambda_applied"].get("away") else 1.0
                            ),
                            "owner_policy_cap": _pm_cap,
                            "variant": _variant_key,
                        }
                logger.info(
                    f"       [PlayerModule→λ] mode={_pm_mode} cap=±{_pm_cap} status "
                    f"H={player_module['home']['status']}/A={player_module['away']['status']} | "
                    + (f"APPLIED {', '.join(applied)} → λ H={player_module['home']['lambda_injection'].get('after')} "
                       f"A={player_module['away']['lambda_injection'].get('after')}" if applied
                       else f"tak inject ({'; '.join(skipped) or 'no eligible side'}) → report-only"))
            except Exception as e:
                logger.warning(f"       Player module λ-apply failed (non-critical): {e}")

            # Persist snapshot (forward validation) — setelah varian + lambda_applied terisi
            if persist:
                try:
                    import json as _jpm
                    from backend.models.database import PlayerModuleSnapshot
                    self.db.add(PlayerModuleSnapshot(
                        match_id=match_id,
                        report_json=_jpm.dumps(player_module, ensure_ascii=False, default=str),
                    ))
                    self.db.commit()
                except Exception as e:
                    logger.warning(f"       PlayerModuleSnapshot persist failed (non-critical): {e}")

        if persist and (_absence_ownership["home"] or _absence_ownership["away"]):
            try:
                self._persist_absence_ownership_audit(
                    match_id=match.id,
                    prediction_run_id=(
                        f"absence:{match.id}:"
                        f"{datetime.utcnow().isoformat(timespec='microseconds')}"
                    ),
                    home_team=match.home_team,
                    away_team=match.away_team,
                    audit=_absence_ownership,
                )
            except Exception as e:
                logger.warning("       [AbsenceOwnership] persistence failed (non-critical): %s", e)

        # Rest days quantitative adjustment (Lago-Peñas 2011)
        from backend.core.ablation import disabled as _abl_rest
        if not _abl_rest("rest_adj"):
            self._apply_rest_adjustment(home_stats, away_stats, match.home_team, match.away_team)

        # SC composite features — quantify Sofascore stats yang sebelumnya cuma untuk LLM
        from backend.core.math.sc_features import (
            compute_sc_features, dvi_lambda_factor, ibq_lambda_factor,
        )
        home_sc = compute_sc_features(home_stats)
        away_sc = compute_sc_features(away_stats)
        home_stats["sc_features"] = home_sc
        away_stats["sc_features"] = away_sc
        _apply_sc_lambda = not (
            _source_arbitration
            and _source_arbitration.production_selected
            and _source_arbitration.tier in {"A", "C"}
        )

        # Apply DVI (defensive vulnerability) → boost λ_opponent
        from backend.core.ablation import disabled as _abl_sc
        if (_apply_sc_lambda and home_sc["dvi"] is not None
                and "adj_lambda" in away_stats and not _abl_sc("dvi")):
            f = dvi_lambda_factor(home_sc["dvi"])
            if abs(f - 1.0) >= 0.005:
                old_lam = away_stats["adj_lambda"]
                new_lam = round(max(0.3, min(4.5, old_lam * f)), 3)
                away_stats["adj_lambda"] = new_lam
                away_stats.setdefault("_ou_adj_factors", []).append(f)
                logger.info(f"       DVI[{match.home_team}={home_sc['dvi']}] → λ_{match.away_team} {old_lam}→{new_lam} (×{f:.3f})")
        if (_apply_sc_lambda and away_sc["dvi"] is not None
                and "adj_lambda" in home_stats and not _abl_sc("dvi")):
            f = dvi_lambda_factor(away_sc["dvi"])
            if abs(f - 1.0) >= 0.005:
                old_lam = home_stats["adj_lambda"]
                new_lam = round(max(0.3, min(4.5, old_lam * f)), 3)
                home_stats["adj_lambda"] = new_lam
                home_stats.setdefault("_ou_adj_factors", []).append(f)
                logger.info(f"       DVI[{match.away_team}={away_sc['dvi']}] → λ_{match.home_team} {old_lam}→{new_lam} (×{f:.3f})")

        # Apply IBQ (in-box quality) → refine λ_self (clinical teams convert better)
        if (_apply_sc_lambda and home_sc["ibq"] is not None
                and "adj_lambda" in home_stats and not _abl_sc("ibq")):
            f = ibq_lambda_factor(home_sc["ibq"])
            if abs(f - 1.0) >= 0.005:
                old_lam = home_stats["adj_lambda"]
                new_lam = round(max(0.3, min(4.5, old_lam * f)), 3)
                home_stats["adj_lambda"] = new_lam
                home_stats.setdefault("_ou_adj_factors", []).append(f)
                logger.info(f"       IBQ[{match.home_team}={home_sc['ibq']}] → λ_self {old_lam}→{new_lam} (×{f:.3f})")
        if (_apply_sc_lambda and away_sc["ibq"] is not None
                and "adj_lambda" in away_stats and not _abl_sc("ibq")):
            f = ibq_lambda_factor(away_sc["ibq"])
            if abs(f - 1.0) >= 0.005:
                old_lam = away_stats["adj_lambda"]
                new_lam = round(max(0.3, min(4.5, old_lam * f)), 3)
                away_stats["adj_lambda"] = new_lam
                away_stats.setdefault("_ou_adj_factors", []).append(f)
                logger.info(f"       IBQ[{match.away_team}={away_sc['ibq']}] → λ_self {old_lam}→{new_lam} (×{f:.3f})")

        logger.info(
            f"       SC-Features → {match.home_team}: dvi={home_sc['dvi']} spt={home_sc['spt']} "
            f"cai={home_sc['cai']} ibq={home_sc['ibq']} tci={home_sc['tci']}"
        )
        logger.info(
            f"       SC-Features → {match.away_team}: dvi={away_sc['dvi']} spt={away_sc['spt']} "
            f"cai={away_sc['cai']} ibq={away_sc['ibq']} tci={away_sc['tci']}"
        )

        # 8c-WS. WhoScored + FotMob + H2H features — replace/supplement sc_* Sofascore.
        # Club: ws_cache JSON | NT: PlayerStats aggregate. Non-critical, silent on failure.
        _ws_features: dict = {}
        try:
            from backend.services.ws_team_features_service import get_match_ws_features
            _is_nt_flag = bool(match.league and match.league in _NT_COMPETITIONS)
            _ws_features = get_match_ws_features(
                home_team=match.home_team,
                away_team=match.away_team,
                league=match.league or "",
                league_id=getattr(match, "league_id", match.league or ""),
                season=home_stats.get("season") or "",
                is_nt=_is_nt_flag,
                db=self.db,
                # Satu sampel H2H harus dipakai oleh prompt dan selector.
                h2h_records=h2h,
            )
            _tier = _ws_features.get("data_tier", "SPARSE")
            logger.info(
                f"       WS-Features tier={_tier} "
                f"home={'OK' if _ws_features.get('home_ws') else '-'} "
                f"away={'OK' if _ws_features.get('away_ws') else '-'} "
                f"h2h={'OK' if _ws_features.get('h2h') else '-'} "
                f"fm_h={'OK' if _ws_features.get('home_fm') else '-'} "
                f"fm_a={'OK' if _ws_features.get('away_fm') else '-'}"
            )
        except Exception as _ws_err:
            logger.warning(f"  [WS-Features] failed (non-critical): {_ws_err}")

        # [Snapshot] Build prematch graph snapshot — freeze state BEFORE LLM/math.
        # Tidak mengubah production pick. Untuk corpus + auditability.
        _history_ctx: dict | None = None
        try:
            from backend.services.whoscored_match_context_service import get_match_history_context
            _history_ctx = get_match_history_context(self.db, match_id)
        except Exception:
            pass

        _source_snapshot: dict = {}
        _feature_snapshot: dict = {}
        _audit_snapshot: dict = {}
        _prediction_readiness: dict = {}
        try:
            from backend.core.prediction.snapshot_builder import (
                build_source_snapshot,
                build_feature_snapshot,
                build_audit_snapshot,
            )
            _source_snapshot = build_source_snapshot(
                self.db, match_id, match,
                home_stats, away_stats, home_lineup, market_odds, _history_ctx,
            )
            _feature_snapshot = build_feature_snapshot(
                self.db, match_id, match,
                home_stats, away_stats, home_lineup, away_lineup,
                market_odds, _history_ctx, _player_join_report,
            )
            _audit_snapshot = build_audit_snapshot(self.db, match_id)
            if _source_arbitration:
                _arb_payload = _source_arbitration.to_dict()
                _source_snapshot["team_stats_arbitration"] = _arb_payload
                _feature_snapshot["team_stats_arbitration"] = _arb_payload
            elif _source_arbitration_error:
                _arb_payload = {
                    "policy_version": "team_stats_source_policy_v2",
                    "production_selected": False,
                    "reason_codes": ["ARBITRATION_RUNTIME_ERROR"],
                    "error": _source_arbitration_error,
                }
                _source_snapshot["team_stats_arbitration"] = _arb_payload
                _feature_snapshot["team_stats_arbitration"] = _arb_payload
            if _competition_context:
                _competition_payload = _competition_context.to_dict()
                _source_snapshot["competition_context"] = _competition_payload
                _feature_snapshot["competition_context"] = _competition_payload
                _source_snapshot["team_stats_cutover"] = _competition_stats_cutover
                _feature_snapshot["team_stats_cutover"] = _competition_stats_cutover
            if _input_scope_payload is not None:
                _source_snapshot["domestic_cup_input_scope"] = _input_scope_payload
                _feature_snapshot["domestic_cup_input_scope"] = _input_scope_payload
            logger.info(
                f"  [Snapshot] source={_source_snapshot.get('sources',{}).get('team_statistics_home','?')} "
                f"| form={_source_snapshot.get('sources',{}).get('form_source','?')} "
                f"| odds={_source_snapshot.get('sources',{}).get('odds','?')} "
                f"| audit={_audit_snapshot.get('prediction_audit_result', _audit_snapshot.get('graph_audit_result','?'))}"
            )
            # Preserve the existing readiness definition of odds staleness, but
            # carry it into candidate construction as execution metadata.  It
            # does not affect probabilities or market direction; it prevents a
            # stale quote from first winning Best Bet and only then being cleaned
            # up by readiness.
            _odds_stale = (
                (_audit_snapshot.get("details") or {}).get("odds", {}).get("status") == "STALE"
                or "ODDS_1XBET_STALE" in set(_audit_snapshot.get("warnings") or [])
            )
            if market_odds and _odds_stale:
                market_odds = {**market_odds, "quote_stale": True}
        except Exception as _snap_err:
            logger.warning(f"  [Snapshot] build failed (non-critical): {_snap_err}")

        # 8g. Context brief berita (Opsi A peta BB×AI) — CONTEXT_BRIEF_MODE:
        # off (DEFAULT) / shadow (generate+snapshot, TAK masuk prompt) / on.
        #
        # Default `off` sejak 2026-08-01, setelah fase ukurnya SELESAI dan hasilnya
        # negatif (lihat CLAUDE.md): dari 20 absensi korpus hanya ~1-2 yang genuin,
        # dan plafon inputnya rendah (1,8% judul membawa kosakata berita-tim).
        # Biayanya nyata dan diukur dari `generated_at` snapshot berurutan: median
        # 9,6s, p90 33,1s, max 79,8s per match — ditambahkan ke SETIAP predict match
        # upcoming, tanpa cache, untuk hasil yang di mode shadow langsung dibuang.
        # Menyalakan lagi = keputusan sadar (`CONTEXT_BRIEF_MODE=shadow`), dan itu
        # hanya masuk akal setelah retrieval mengambil BODY artikel, bukan judul saja.
        #
        # Guard PIT: HANYA match yang belum mulai — berita hari-ini utk match lampau
        # (backtest/finished) = look-ahead, jadi kelasnya di-skip struktural, bukan
        # diserahkan ke disiplin pemanggil. FAST_PREDICT ikut men-skip (biaya+latensi).
        _ctx_brief = None
        try:
            _cb_mode = os.getenv("CONTEXT_BRIEF_MODE", "off").lower()
            _match_upcoming = bool(
                match.match_date and match.match_date > datetime.now()
            )
            if (_cb_mode in ("shadow", "on") and _match_upcoming and not _analysis_only
                    and not _fast_predict and (persist or _cb_mode == "on")):
                from backend.services.context_brief_service import (
                    format_brief_for_prompt,
                    generate_context_brief,
                )
                _ctx_brief = generate_context_brief(
                    self.db, match, mode=_cb_mode, persist=persist,
                    llm_budget=_prediction_llm_budget)
                if _ctx_brief:
                    logger.info(
                        f"       [CtxBrief] mode={_cb_mode} coverage="
                        f"{_ctx_brief['brief']['coverage']} artikel="
                        f"{_ctx_brief['n_articles']['home']}/"
                        f"{_ctx_brief['n_articles']['away']}"
                        + (" → masuk prompt Turn 1" if _cb_mode == "on" else
                           " (shadow — tak masuk prompt)")
                    )
        except Exception as _cb_err:
            logger.warning(f"       [CtxBrief] gagal (non-critical): {_cb_err}")

        # 8h. Self-consistency vote (SHADOW) — gating dihitung DI SINI, bukan di
        # llm_service, karena `persist` cuma ada di sini dan llm_service sengaja
        # dijaga bebas-DB. Syarat nyala:
        #   - TURN1_VOTE_SHADOW=shadow (default) — `off` mematikan total
        #   - use_llm_turn1: tanpa Turn 1 tak ada pick kanonik untuk diukur
        #   - persist: shadow yang tak tersimpan = bayar N panggilan untuk nol data
        #     (pola sama `(persist or mode=="on")` di blok context_brief di atas)
        #   - bukan FAST_PREDICT (biaya + latensi)
        #   - bukan backtest, KECUALI mode `shadow+backtest` eksplisit
        # Tidak ada guard "upcoming-only" seperti context_brief: sampling ini tak
        # menyentuh data eksternal sama sekali (model yang sama, prompt yang sama,
        # di-sample ulang), jadi tak ada jalur look-ahead. Match finished justru
        # BERGUNA — hasilnya sudah diketahui, jadi dataset korelasi bisa dibangun dalam
        # hitungan jam alih-alih menunggu berbulan-bulan data forward.
        #
        # TAPI itu harus jadi run yang DISENGAJA, bukan efek samping yang menempel
        # selamanya di tiap bulk run: `backtest_25.py` memakai persist=True, jadi tanpa
        # guard `not backtest` setiap regenerasi korpus diam-diam jadi 11 panggilan
        # LLM per match (~82 detik/match terukur, vs ~8 detik) — perlambatan 10× yang
        # tak diminta siapa pun. Karena itu `shadow` = produksi saja; membangun dataset
        # korelasi dari match finished = `TURN1_VOTE_SHADOW=shadow+backtest` eksplisit.
        _vote_mode = os.getenv("TURN1_VOTE_SHADOW", "shadow").lower()
        _vote_eligible = bool(
            _vote_mode in ("shadow", "shadow+backtest")
            and (not backtest or _vote_mode == "shadow+backtest")
            and use_llm_turn1 and persist and not _fast_predict and not _analysis_only
        )
        # Deterministic 20% sampling is stable across retries and does not skew
        # toward whichever jobs happen to be retried. League/tier remain in the
        # hash so every stratum is represented over time without storing a random
        # assignment before the canonical prediction exists.
        _probe_rate = min(1.0, max(0.0, float(os.getenv("TURN1_CONSENSUS_PROBE_RATE", "0.20"))))
        _probe_key = f"{match.id}|{match.league}|{match.season or ''}|deepseek_runtime_v1"
        _probe_bucket = int(hashlib.sha256(_probe_key.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
        _vote_shadow = _vote_eligible and _probe_bucket < _probe_rate
        if _vote_eligible and not _vote_shadow:
            logger.info("       [Consensus-Probe] skipped by deterministic sampling (rate=%.0f%%)", _probe_rate * 100)

        # 9. Call Ollama (dengan market odds + lineup + player stats jika tersedia)
        logger.info(f"  [8/8] Calling LLM ({self.model})...")
        _model_home_stats = dict(home_stats)
        _model_away_stats = dict(away_stats)
        _model_home_stats.pop("_source_arbitration", None)
        _model_away_stats.pop("_source_arbitration", None)
        if _ctx_brief and _ctx_brief.get("mode") == "on":
            _ctx_text = format_brief_for_prompt(_ctx_brief)
            if _ctx_text:
                _model_home_stats["context_brief_text"] = _ctx_text
        _model_ws_features = (
            None
            if _source_arbitration and _source_arbitration.production_selected
            else (_ws_features or None)
        )
        # Collection admission is observational and configuration-gated.  A
        # disabled/misconfigured collection never changes this Python baseline.
        _shadow_collection = None
        try:
            from backend.core.shadow_collection import collection_assignment
            _shadow_collection = collection_assignment(
                match_id=match.id, prediction_as_of=(_history_cutoff or datetime.utcnow()).isoformat(),
            )
            if _shadow_collection.get("assigned"):
                from backend.services.deepseek_evaluation_service import register_treatment
                register_treatment(self.db, _shadow_collection["treatment"])
                self.db.commit()
        except Exception as _collection_exc:
            self.db.rollback()
            logger.warning("[ShadowCollection] unavailable (non-critical): %s", _collection_exc)
        # This is a separate, opt-in PAPER_TRADING arm.  Registration only
        # provides the immutable identity and kill-switch record; it is not a
        # Case-5 promotion and never changes the published Python control.
        _paper_trading = None
        if os.getenv("LLM_INFLUENCE_MODE", "off").strip().lower() == "paper_full_experimental":
            try:
                from backend.core.paper_trading_experiment import paper_assignment
                from backend.services.deepseek_evaluation_service import register_treatment
                _paper_trading = paper_assignment()
                if _paper_trading.get("assigned"):
                    _paper_row = register_treatment(self.db, _paper_trading["treatment"])
                    self.db.commit()
                    # Read the persisted kill switch before allowing a single
                    # hypothetical treatment computation.
                    _paper_trading = paper_assignment(kill_switch_active=bool(_paper_row.kill_switch_active))
            except Exception as _paper_exc:
                self.db.rollback()
                logger.warning("[PaperTrading] admission unavailable (non-critical): %s", _paper_exc)
                _paper_trading = {
                    "assigned": False,
                    "reason": "PAPER_TREATMENT_ADMISSION_FAILED",
                    "policy_effect": "NONE",
                }
        # Production early canary is a separate, Case-5-authorized treatment.
        # Runtime never auto-registers or auto-promotes it; missing/drifted/
        # killed identity deterministically assigns the Python-only arm.
        _production_canary = None
        if os.getenv("LLM_INFLUENCE_MODE", "off").strip().lower() == "production_early_canary":
            try:
                from backend.core.production_early_canary import production_canary_assignment
                _production_canary = production_canary_assignment(self.db, cohort_key=match.id)
            except Exception as _canary_admission_exc:
                logger.exception("[ProductionCanary] admission failed closed")
                _production_canary = {
                    "assigned": False, "assigned_arm": "CONTROL",
                    "reason": "PRODUCTION_CANARY_ADMISSION_FAILED", "policy_effect": "NONE",
                    "detail": str(_canary_admission_exc)[:180],
                }
        # V3.2 is an independent research mirror. It is enabled only for a
        # persisted, non-backtest prediction and never participates in the
        # CONTROL/CANARY assignment or treatment publication.
        _v32_mirror_enabled = False
        _v32_mirror_config = None
        if persist and not backtest and not _analysis_only:
            try:
                from backend.core.deepseek_v32_shadow_mirror import (
                    collection_active, load_v32_shadow_mirror_config,
                )
                _v32_mirror_config = load_v32_shadow_mirror_config()
                _v32_mirror_enabled = collection_active(_v32_mirror_config)
            except Exception as _v32_config_exc:
                logger.warning("[V3.2-Shadow] config unavailable; mirror disabled: %s", _v32_config_exc)
        result = predict_match(
            home_team=match.home_team,
            away_team=match.away_team,
            home_stats=_model_home_stats,
            away_stats=_model_away_stats,
            h2h=h2h,
            home_record=home_record,
            away_record=away_record,
            home_streaks=home_streaks,
            away_streaks=away_streaks,
            market_odds=market_odds,
            home_lineup=home_lineup,
            away_lineup=away_lineup,
            home_players=home_players,
            away_players=away_players,
            player_module=player_module,
            model=self.model,
            match_league=match.league,
            cup_context=cup_context,
            uefa_phase_policy=(
                dict(_uefa_phase_policy)
                if _uefa_phase_policy is not None else None
            ),
            domestic_cup_policy_context=_domestic_cup_policy_context,
            home_ah_form=home_ah_form,
            away_ah_form=away_ah_form,
            log_queue=self.log_queue,
            use_llm_turn1=use_llm_turn1,
            league_ha_ratio=_league_ha_ratio,
            home_btts_rate=_home_btts_rate,
            away_btts_rate=_away_btts_rate,
            ws_features=_model_ws_features,
            vote_shadow=_vote_shadow,
            match_id=match.id,
            # Evidence claims are point-in-time bound.  Historical replays do
            # not get to relabel today's cache as information known pre-match.
            prediction_as_of=(_history_cutoff or datetime.utcnow()).isoformat(),
            historical_evidence_strict=bool(backtest and match.match_date),
            kickoff_at=match.match_date,
            prediction_id=llm_budget_id,
            shadow_collection_assignment=_shadow_collection,
            paper_trading_assignment=_paper_trading,
            production_canary_assignment=_production_canary,
            v32_shadow_mirror=_v32_mirror_enabled,
        )

        # Private handoff only. It is removed before every audit/public view and
        # scheduled after the deterministic production result is persisted.
        _v32_mirror_input = result.pop("_v32_shadow_mirror_input", None)

        # Canonical DeepSeek is a required decision dependency for active Tier A/B
        # policy.  Do not persist a mixed-quality market set when the provider is
        # unavailable; the route will expose this as a deferred job for retry.
        if result.get("deferred_provider"):
            self._write_llm_runtime_audit(match, result.get("deferred_provider") or {}, result=result)
            logger.warning("⏸ PREDICT DEFERRED %s: %s", tag, result["deferred_provider"])
            return result

        if "error" in result:
            logger.error(f"✗ PREDICT FAILED {tag}: {result['error']}")
            return result

        if _analysis_only:
            result["analysis_only"] = True
            result["analysis_only_reason"] = (
                "KICKOFF_DEADLINE_EXPIRED"
                if _temporal.get("temporal_status") == "KICKOFF_DEADLINE_EXPIRED"
                else "HISTORICAL_MATCH"
            )
            result["temporal"] = _temporal

        self._write_llm_runtime_audit(match, result.get("llm_runtime") or {}, result=result)
        if not _analysis_only:
            self._write_llm_counterfactual_snapshot(match, result)
            self._write_llm_market_candidate_snapshots(match, result)
            self._write_paper_trading_snapshot(match, result, prediction_id=llm_budget_id)

        # The consensus probe is intentionally low-priority and asynchronous.  A
        # separate session avoids sharing this request's SQLAlchemy session across
        # worker threads; remove the Future before result serialization.
        _vote_future = result.pop("_turn1_vote_future", None)
        if _vote_future is not None:
            self._schedule_consensus_snapshot(
                match, _vote_future, mode=_vote_mode,
                treatment_identity=(result.get("llm_1x2_policy") or {}).get("treatment_identity"),
            )

        result["player_module"] = player_module   # Tahap 1: report-only (λ tak disentuh)
        result["absence_ownership"] = _absence_ownership
        result["context_brief"] = _ctx_brief      # Opsi A: shadow/on (observabilitas)
        if isinstance(result.get("poisson_probs"), dict):
            # Make the PIT entry self-identifying without deriving any value
            # from mutable time or post-match state.
            result["poisson_probs"].setdefault("prediction_id", _prediction_llm_budget.prediction_id)
            result["poisson_probs"].setdefault(
                "prediction_as_of", _prediction_llm_budget.snapshot().get("prediction_started_at")
            )
            _domestic_cup_policy = result["poisson_probs"].get(
                "domestic_cup_policy"
            )
            if isinstance(_domestic_cup_policy, dict):
                if _feature_snapshot:
                    _feature_snapshot["domestic_cup_policy"] = _domestic_cup_policy
                if _source_snapshot:
                    _source_snapshot["domestic_cup_policy"] = _domestic_cup_policy
            _runtime_uefa_policy = result["poisson_probs"].get("uefa_phase_policy")
            if isinstance(_runtime_uefa_policy, dict):
                if _feature_snapshot:
                    _feature_snapshot["uefa_phase_policy"] = _runtime_uefa_policy
                if _source_snapshot:
                    _source_snapshot["uefa_phase_policy"] = _runtime_uefa_policy

        if _input_scope_payload is not None:
            try:
                from backend.core.prediction.domestic_cup_strength_shadow import (
                    build_strength_shadow,
                )
                _domestic_cup_strength_shadow = build_strength_shadow(
                    input_scope=_input_scope,
                    competition_context=(
                        _competition_context.to_dict() if _competition_context else None
                    ),
                    production_poisson=result.get("poisson_probs"),
                    kickoff_at=match.match_date,
                    captured_at=_now_wib_naive(),
                )
                if _feature_snapshot:
                    _feature_snapshot["domestic_cup_strength_shadow"] = (
                        _domestic_cup_strength_shadow)
            except Exception as _cup_shadow_err:
                logger.warning(
                    "       [CupStrengthShadow] capture failed (production unaffected): %s",
                    _cup_shadow_err,
                )

        if _domestic_cup_match_state is not None:
            try:
                from backend.core.prediction.domestic_cup_match_state_shadow import (
                    build_match_state_shadow,
                )
                _domestic_cup_match_state_shadow = build_match_state_shadow(
                    match_state=_domestic_cup_match_state.to_dict(),
                    production_poisson=result.get("poisson_probs"),
                    kickoff_at=match.match_date,
                    captured_at=_now_wib_naive(),
                )
                if _feature_snapshot:
                    _feature_snapshot["domestic_cup_match_state"] = (
                        _domestic_cup_match_state.to_dict()
                    )
                    _feature_snapshot["domestic_cup_match_state_shadow"] = (
                        _domestic_cup_match_state_shadow
                    )
            except Exception as _cup_state_shadow_err:
                logger.warning(
                    "       [CupMatchStateShadow] capture failed (production unaffected): %s",
                    _cup_state_shadow_err,
                )

        # Tulis snapshot vote (APPEND-ONLY). Ditulis DI SINI, bukan di llm_service,
        # supaya modul itu tetap bebas-DB. Gagal menulis TIDAK boleh menjatuhkan
        # prediksi — ini observabilitas, bukan jalur keputusan.
        _t1_vote = result.get("turn1_vote")
        if _vote_shadow and _t1_vote:
            try:
                self._write_turn1_vote_snapshot(match, _t1_vote, mode=_vote_mode)
            except Exception as _vs_err:
                logger.warning(f"       [Turn1-Vote] gagal menulis snapshot (non-critical): {_vs_err}")
        if _feature_snapshot:
            _poisson_snapshot = result.get("poisson_probs") or {}
            _feature_snapshot["dc_guard"] = _poisson_snapshot.get("dc_guard")
            # Immutable BTTS provenance for later residual-xGA PIT analysis.
            # This is appended to the prediction snapshot only; it never feeds
            # a market direction, quote, economics, or Best Bet decision.
            _btts_production = _poisson_snapshot.get("p_btts_production") or {}
            _btts_ownership = _poisson_snapshot.get("btts_xga_ownership") or {}
            _feature_snapshot["btts_probability_v3"] = {
                "prediction_id": _prediction_llm_budget.prediction_id,
                "prediction_as_of": _prediction_llm_budget.snapshot().get("prediction_started_at"),
                "lambda_home": _poisson_snapshot.get("lambda_home"),
                "lambda_away": _poisson_snapshot.get("lambda_away"),
                "p_btts_score_matrix": _poisson_snapshot.get("p_btts_score_matrix"),
                "p_btts_production": _btts_production,
                "home_xga": _btts_ownership.get("xga_home"),
                "away_xga": _btts_ownership.get("xga_away"),
                "xga_lineage": _btts_ownership,
                "sample_sizes": {
                    "home_matches": home_stats.get("matches_played"),
                    "away_matches": away_stats.get("matches_played"),
                },
                "legacy_xga_counterfactual": {
                    "signal_probability": _btts_ownership.get("legacy_xga_signal_probability"),
                    "blend_triggered": _btts_ownership.get("legacy_xga_blend_triggered"),
                    "blend_probability": _btts_ownership.get("legacy_xga_blend_probability"),
                    "delta_pp": _btts_ownership.get("legacy_xga_delta_pp"),
                    "production_effect": _btts_ownership.get("production_effect"),
                },
                "policy_version": _poisson_snapshot.get("btts_probability_policy_version"),
            }

        mode = result.get("prediction_mode", "single_shot")
        logger.info(f"       LLM → done (mode={mode})")

        # Quality must reach readiness BEFORE publishing/ranking Best Bet.
        _dq_obj = self._assess_data_quality(
            home_stats, away_stats, market_odds, home_lineup, away_lineup, match.league
        )
        result["data_quality"] = _dq_obj

        # Simpan keputusan selector sebelum readiness memutuskan apakah ia boleh
        # dipublikasikan sebagai Best Bet aktif. Ini membedakan "tidak ada kandidat"
        # dari "kandidat ada tetapi ditahan karena odds/identitas/probabilitas inti".
        _best_bet_before_readiness = (
            dict(result["best_bet"])
            if isinstance(result.get("best_bet"), dict)
            else None
        )
        try:
            from backend.services.prediction_readiness_service import (
                apply_prediction_readiness_gate,
                build_prediction_readiness,
            )
            _prediction_readiness = build_prediction_readiness(
                audit_snapshot=_audit_snapshot,
                market_odds=market_odds,
                model_result=result,
                persist_requested=bool(persist),
                backtest=bool(backtest),
                match_league=match.league,
                competition_context=(
                    _competition_context.to_dict() if _competition_context else None
                ),
                domestic_cup_match_state=(
                    _domestic_cup_match_state.to_dict()
                    if _domestic_cup_match_state else None
                ),
                competition_match_state=(
                    _uefa_competition_state.to_dict()
                    if _uefa_competition_state else None
                ),
                uefa_phase_policy=(
                    dict(_uefa_phase_policy)
                    if _uefa_phase_policy else None
                ),
            )
            if _input_scope_payload is not None:
                _scope_advisories = [
                    code
                    for side in ("home", "away")
                    for code in _input_scope_payload[side].get("reason_codes", [])
                ]
                if _scope_advisories:
                    _advisory = list(
                        _prediction_readiness.get("advisory_reason_codes") or [])
                    _advisory = list(dict.fromkeys([*_advisory, *_scope_advisories]))
                    _blocking = list(
                        _prediction_readiness.get("blocking_reason_codes") or [])
                    _prediction_readiness["advisory_reason_codes"] = _advisory
                    _prediction_readiness["reason_codes"] = list(dict.fromkeys([
                        *_blocking, *_advisory,
                    ]))
            if _analysis_only:
                # Analysis-only is a publication boundary, not a probability
                # mutation. Keep the model analysis but remove all executable
                # Best Bet/value-bet/evidence paths before ranking can run.
                _blocking = list(_prediction_readiness.get("blocking_reason_codes") or [])
                if "ANALYSIS_ONLY_TEMPORAL" not in _blocking:
                    _blocking.append("ANALYSIS_ONLY_TEMPORAL")
                _advisory = list(_prediction_readiness.get("advisory_reason_codes") or [])
                _prediction_readiness.update({
                    "ready_for_market_selection": False,
                    "ready_for_value_bet": False,
                    "ready_for_persist": False,
                    "blocking_reason_codes": _blocking,
                    "reason_codes": list(dict.fromkeys([*_blocking, *_advisory])),
                    "selection_status": (
                        "SUPPRESSED" if isinstance(result.get("best_bet"), dict) else "NO_CANDIDATE"
                    ),
                    "analysis_only": True,
                    "analysis_only_reason": result["analysis_only_reason"],
                    "note": "Analysis-only — match sudah melewati batas prematch; Best Bet dan value bet dinonaktifkan",
                })
            if _feature_snapshot:
                _feature_snapshot["prediction_readiness"] = _prediction_readiness
            if not _prediction_readiness.get("ready_for_market_selection"):
                if result.get("best_bet"):
                    logger.info(
                        "       [Readiness] best_bet cleared: "
                        f"{_prediction_readiness.get('reason_codes', [])}"
                    )
                    _selected_market = (result.get("best_bet") or {}).get("market")
                    _selected_result = result.get(_selected_market) or {}
                    _selected_status = _selected_result.get("economics_status")
                    if _selected_status and _selected_status != "AVAILABLE":
                        _bb_observability = result.setdefault("best_bet_observability", {})
                        _bb_observability["readiness_best_bet_invalidated_after_selection"] = (
                            int(_bb_observability.get("readiness_best_bet_invalidated_after_selection") or 0) + 1
                        )
                        logger.error(
                            "       [BestBet-Econ] invariant breach: readiness invalidated non-executable "
                            "best_bet market=%s economics=%s",
                            _selected_market,
                            _selected_status,
                        )
                apply_prediction_readiness_gate(result, _prediction_readiness)
                if _analysis_only:
                    result["market_selection_note"] = _prediction_readiness["note"]
                    _summary = result.get("summary")
                    if isinstance(_summary, dict):
                        _summary["key_insight"] = "Analysis-only — tidak ada rekomendasi taruhan prematch"
        except Exception as _readiness_err:
            # Readiness adalah batas publikasi taruhan, jadi gagal menghitungnya
            # harus fail-closed. Sebelumnya fallback ini membiarkan Best Bet aktif
            # tepat saat kontrak proteksinya tidak bisa diverifikasi.
            logger.error(f"       [Readiness] gate failed; suppressing best_bet: {_readiness_err}")
            _prediction_readiness = {
                "ready_for_probability_model": False,
                "ready_for_market_selection": False,
                "ready_for_value_bet": False,
                "ready_for_persist": False,
                "reason_codes": ["READINESS_EVALUATION_FAILED"],
                "blocking_reason_codes": ["READINESS_EVALUATION_FAILED"],
                "advisory_reason_codes": [],
                "selection_status": "SUPPRESSED" if _best_bet_before_readiness else "NO_CANDIDATE",
                "note": str(_readiness_err)[:240],
            }
            if _best_bet_before_readiness:
                result["best_bet_suppressed"] = {
                    "candidate": _best_bet_before_readiness,
                    "blocking_reason_codes": ["READINESS_EVALUATION_FAILED"],
                }
            result["best_bet"] = None

        from backend.services.ou_forward_evaluation_service import enforce_entry_contract
        enforce_entry_contract(result, match, market_odds)

        # Explicit production cutover: robust EV replaces the legacy Best Bet
        # only after global readiness has passed.  Its own exact-quote and
        # per-market gates are rechecked inside the economic selector; an
        # economic no-bet is therefore a deliberate abstention, not fallback.
        _legacy_best_bet_for_economics = (
            dict(result["best_bet"]) if isinstance(result.get("best_bet"), dict) else None
        )
        if _aggressive_best_bet:
            from backend.services.best_bet_aggressive_service import POLICY_VERSION as _bb_policy
            result['_best_bet_context'] = {
                'kickoff_wib':match.match_date.isoformat() if match.match_date else None,
                'captured_at':datetime.utcnow().isoformat(),
                'input_eligible':bool(_prediction_readiness.get('ready_for_market_selection')),
                'analysis_only':_analysis_only,
                'blocking_reasons':list(_prediction_readiness.get('blocking_reason_codes') or []),
            }
            result['best_bet_policy_version'] = _bb_policy
        if _prediction_readiness.get("ready_for_market_selection"):
            try:
                from backend.services.best_bet_economics_service import apply_configured_selector
                _economic_diagnostic = apply_configured_selector(result, market_odds, db=self.db)
                if _economic_diagnostic is None:
                    # DeepSeek Best Bet is the explicit production contract;
                    # do not let a legacy/shadow selector-arm environment
                    # silently bypass the candidate set it must choose from.
                    from backend.services.best_bet_economics_service import build_economic_shadow
                    _economic_diagnostic = build_economic_shadow(result, market_odds, db=self.db)
                if _economic_diagnostic is not None:
                    result["best_bet_economics"] = _economic_diagnostic
                    result["best_bet_economics"]["selector_arm"] = "deepseek"
                    result["best_bet_selector"] = "deepseek"
                    result["best_bet_selection_status"] = "DEEPSEEK_PENDING"
                    result["best_bet_economics"]["selection_status"] = "DEEPSEEK_PENDING"
                    logger.info(
                        "       [BestBet-Econ] arm=%s status=%s market=%s",
                        _economic_diagnostic.get("selector_arm"),
                        _economic_diagnostic.get("selection_status"),
                        (result.get("best_bet") or {}).get("market"),
                    )

                    # DeepSeek is the production Best Bet decision-maker.  The
                    # deterministic economics layer still owns quote identity,
                    # settlement, EV and eligibility; DeepSeek may only rank
                    # the resulting executable candidate IDs.  Any provider or
                    # contract failure is deliberately fail-closed to NO_BET.
                    from backend.services.deepseek_best_bet_service import (
                        NoBetAbstention,
                        choose_with_deepseek,
                        fail_closed as fail_closed_deepseek,
                    )
                    try:
                        _deepseek_selection = choose_with_deepseek(
                            result,
                            _economic_diagnostic,
                            home_team=match.home_team,
                            away_team=match.away_team,
                            model=self.model,
                            budget=_prediction_llm_budget,
                        )
                        result["best_bet_economics"]["selection_status"] = "DEEPSEEK_PICK"
                        result["best_bet_selection_status"] = "DEEPSEEK_PICK"
                        result["best_bet_economics"]["deepseek_selection"] = _deepseek_selection
                        logger.info(
                            "       [BestBet-DeepSeek] validated market=%s selection=%s",
                            (result.get("best_bet") or {}).get("market"),
                            (result.get("best_bet") or {}).get("selection"),
                        )
                        logger.info(
                            "       [BestBet-Final] selector=deepseek market=%s selection=%s",
                            (result.get("best_bet") or {}).get("market") or "NO_BET",
                            (result.get("best_bet") or {}).get("selection") or "—",
                        )
                    except NoBetAbstention as _deepseek_abstain:
                        # Abstain yang DISENGAJA, bukan kegagalan. Dua bedanya
                        # dari cabang di bawah, dan keduanya penting:
                        #
                        #  * level INFO, bukan ERROR — saat tak ada kandidat
                        #    eksekutabel, provider tidak pernah dihubungi sama
                        #    sekali, jadi "failed closed" membuat pembaca log
                        #    memburu kegagalan provider yang tak pernah ada.
                        #  * TIDAK memanggil `fail_closed_deepseek` — pemanggil
                        #    di dalam sudah menulis alasan SPESIFIK
                        #    (`NO_EXECUTABLE_CANDIDATE` / `DEEPSEEK_NO_BET`),
                        #    dan menimpanya dengan `DEEPSEEK_SELECTION_UNAVAILABLE`
                        #    yang generik justru membuang satu-satunya keterangan
                        #    kenapa tak ada taruhan.
                        result["best_bet"] = None
                        result["best_bet_selector"] = "deepseek"
                        result["best_bet_selection_status"] = "NO_BET"
                        result["best_bet_economics"]["selection_status"] = "NO_BET"
                        logger.info(
                            "       [BestBet-DeepSeek] abstain=%s — tak ada kontrak yang layak dipasang",
                            _deepseek_abstain.reason,
                        )
                        logger.info("       [BestBet-Final] selector=deepseek market=NO_BET selection=—")
                    except Exception as _deepseek_bb_err:
                        fail_closed_deepseek(
                            result,
                            "DEEPSEEK_SELECTION_UNAVAILABLE",
                            str(_deepseek_bb_err),
                        )
                        result["best_bet_selector"] = "deepseek"
                        result["best_bet_selection_status"] = "NO_BET"
                        result["best_bet_economics"]["selection_status"] = "NO_BET"
                        logger.error(
                            "       [BestBet-DeepSeek] failed closed: %s",
                            _deepseek_bb_err,
                        )
                        logger.info("       [BestBet-Final] selector=deepseek market=NO_BET selection=—")
            except Exception as _bb_econ_select_err:
                # The approved production arm still fails closed if the
                # deterministic economic contract cannot be constructed.
                logger.error("       [BestBet-Econ] selector failed closed: %s", _bb_econ_select_err)
                result["best_bet_suppressed"] = {
                    "candidate": _legacy_best_bet_for_economics,
                    "blocking_reason_codes": ["ROBUST_EV_SELECTOR_FAILED"],
                }
                result["best_bet"] = None

        # Persist only after the normal Python readiness/economic selector has
        # produced the actual published treatment Best Bet.
        result.setdefault("probability_mode", result.get("prediction_mode", "python_only"))
        result.setdefault("best_bet_selector", "deepseek" if result.get("best_bet_economics") else "none")
        result.setdefault(
            "best_bet_selection_status",
            "DEEPSEEK_PICK" if (result.get("deepseek_best_bet") or {}).get("validated") else "NO_BET",
        )
        enforce_entry_contract(result, match, market_odds)
        from backend.services.prediction_readiness_service import finalize_best_bet_readiness
        if _aggressive_best_bet:
            from backend.services.best_bet_aggressive_service import validate_published
            validate_published(result, market_odds)
        _prediction_readiness = finalize_best_bet_readiness(_prediction_readiness, result)
        result["prediction_readiness"] = _prediction_readiness
        if _feature_snapshot:
            _feature_snapshot["prediction_readiness"] = _prediction_readiness
            _feature_snapshot['ah_direction_policy_version'] = (result.get('asian_handicap') or {}).get('direction_policy_version')
            _feature_snapshot['best_bet_policy_version'] = result.get('best_bet_policy_version')
            _feature_snapshot['best_bet_coverage'] = result.get('best_bet_coverage')
        _canary_diag = result.get("production_canary") or {}
        if _canary_diag.get("status") == "CANARY_APPLIED":
            _control_arm = _canary_diag.get("control") or {}
            _treatment_arm = _canary_diag.get("treatment") or {}
            _control_published_best = (
                copy.deepcopy(_control_arm.get("best_bet"))
                if _prediction_readiness.get("ready_for_market_selection") else None
            )
            _treatment_published_best = copy.deepcopy(result.get("best_bet"))
            for _arm, _published_best in (
                (_control_arm, _control_published_best),
                (_treatment_arm, _treatment_published_best),
            ):
                _arm["economic_candidate_best_bet"] = copy.deepcopy(_arm.get("best_bet"))
                _arm["best_bet"] = _published_best
                _arm["published_best_bet"] = copy.deepcopy(_published_best)
                _arm["stake"] = 1.0 if _published_best else 0.0
        self._write_production_canary_snapshot(match, result, prediction_id=llm_budget_id)

        # 10. Hapus prediksi lama + simpan baru — HANYA bila persist=True.
        # Mode no-persist (default backtest): state produksi tak disentuh sama sekali.
        if not persist:
            saved_types = []
            logger.info("       [No-persist] Hasil TIDAK ditulis ke DB (mode backtest/eksperimen)")
        else:
            # Hapus AccuracyLog terkait dulu agar tidak jadi orphan / double-count
            old_pred_ids = [
                p.id for p in self.db.query(Prediction.id).filter(Prediction.match_id == match_id).all()
            ]
            if old_pred_ids:
                self.db.query(AccuracyLog).filter(AccuracyLog.prediction_id.in_(old_pred_ids)).delete(
                    synchronize_session=False
                )
            self.db.query(Prediction).filter(Prediction.match_id == match_id).delete()

            # 9. Simpan prediksi baru
            saved_types = self._save_predictions(match_id, result)

        # 9b. CLV: snapshot odds saat prediksi dibuat
        if persist and market_odds and not _analysis_only:
            try:
                import json as _json_clv
                from backend.services.odds_service import build_clv_snapshot
                _odds_snap = build_clv_snapshot(market_odds)
                if _odds_snap:
                    _snap_json = _json_clv.dumps(_odds_snap, ensure_ascii=False)
                    # Set pada semua prediction rows yang baru disimpan
                    self.db.query(Prediction).filter(
                        Prediction.match_id == match_id,
                        Prediction.prediction_type.in_(saved_types),
                    ).update(
                        {Prediction.odds_at_prediction: _snap_json},
                        synchronize_session="fetch",
                    )
                    logger.info(f"       CLV snapshot → {len(_odds_snap) - 1} markets")
            except Exception as e:
                logger.warning(f"       CLV snapshot failed (non-critical): {e}")

        # Forward-only O/U evidence.  Keep the exact selected line and its
        # executable entry quote in an isolated table; it is never consulted by
        # selector/gates and survives future Prediction regeneration.
        if persist and not _analysis_only:
            try:
                from backend.services.ou_forward_evaluation_service import capture_entry_snapshot
                from backend.services.ou_replay_service import persist_snapshot
                _ou_captured_at = datetime.utcnow()
                enforce_entry_contract(result, match, market_odds, captured_at=_ou_captured_at)
                if not result.get("_ou_replay"):
                    from backend.services.ou_forward_evaluation_service import block_execution
                    block_execution(result, "MISSING_OU_REPLAY_SNAPSHOT")
                persist_snapshot(self.db, match, result, captured_at=_ou_captured_at,
                                 input_quality={"source": _source_snapshot, "features": _feature_snapshot, "audit": _audit_snapshot, "readiness": _prediction_readiness})
                _ou_eval = capture_entry_snapshot(
                    self.db, match=match, result=result, market_odds=market_odds, captured_at=_ou_captured_at,
                )
                if (result.get("over_under") or {}).get("gated"):
                    _ou_blocked = result["over_under"]
                    self.db.query(Prediction).filter_by(match_id=match.id, prediction_type="over_under").update({
                        "is_gated": True, "confidence": _ou_blocked.get("confidence"),
                        "raw_confidence": _ou_blocked.get("raw_confidence"),
                        "execution_status": _ou_blocked.get("execution_status"),
                        # Baris O/U sudah ditulis di langkah 9, SEBELUM kontrak/entry block
                        # berjalan — tanpa ikut menulis ulang `reasoning`, alasan gate-nya
                        # hilang dari DB walau item sudah membawanya.
                        "reasoning": _ou_blocked.get("reasoning")})
                self.db.commit()
                if _ou_eval:
                    logger.info(
                        "       [OU-FwdEval] entry=%s line=%s %s",
                        _ou_eval.entry_status, _ou_eval.line, _ou_eval.direction,
                    )
            except Exception as _ou_eval_error:
                self.db.rollback()
                from backend.services.ou_forward_evaluation_service import block_execution
                block_execution(result, "OU_EVIDENCE_PERSISTENCE_FAILED")
                self.db.query(Prediction).filter_by(match_id=match.id, prediction_type="over_under").update({
                    "is_gated": True, "confidence": .52, "raw_confidence": .52,
                    "execution_status": "OU_EVIDENCE_PERSISTENCE_FAILED",
                    "reasoning": (result.get("over_under") or {}).get("reasoning")})
                self.db.commit()
                logger.warning("       [OU-FwdEval] execution blocked; entry snapshot failed: %s", _ou_eval_error)
            try:
                from backend.services.eu_forward_evaluation_service import capture_entry_snapshot
                _eu_eval = capture_entry_snapshot(
                    self.db, match=match, result=result, market_odds=market_odds,
                )
                if _eu_eval:
                    logger.info(
                        "       [EU-FwdEval] entry=%s side=%s line=%s %s",
                        _eu_eval.entry_status, _eu_eval.side, _eu_eval.line,
                        "quote_bound" if _eu_eval.entry_odds is not None else "quote_missing",
                    )
            except Exception as _eu_eval_error:
                logger.warning("       [EU-FwdEval] entry snapshot failed (non-critical): %s", _eu_eval_error)
            try:
                from backend.services.ah_forward_evaluation_service import (
                    PRODUCTION_SELECTOR_ARM,
                    capture_entry_snapshot,
                )
                _ah_eval = capture_entry_snapshot(
                    self.db,
                    match=match,
                    result=result,
                    market_odds=market_odds,
                    selector_arm=(
                        (result.get("asian_handicap") or {}).get("selector_arm")
                        or PRODUCTION_SELECTOR_ARM
                    ),
                )
                if _ah_eval:
                    logger.info(
                        "       [AH-FwdEval] entry=%s side=%s line=%s %s",
                        _ah_eval.entry_status, _ah_eval.side, _ah_eval.line,
                        "quote_bound" if _ah_eval.entry_odds is not None else "quote_missing",
                    )
            except Exception as _ah_eval_error:
                logger.warning("       [AH-FwdEval] entry snapshot failed (non-critical): %s", _ah_eval_error)
            # Every experimental AH policy is captured independently from the
            # production pick.  A failure in one shadow arm must never prevent
            # the executable production evidence from being frozen.
            try:
                from backend.services.ah_forward_evaluation_service import (
                    capture_price_aware_shadow_snapshot,
                )
                _ah_price_shadow = capture_price_aware_shadow_snapshot(
                    self.db, match=match, result=result, market_odds=market_odds,
                )
                if _ah_price_shadow:
                    logger.info(
                        "       [AH-FwdEval:PriceShadow] entry=%s side=%s line=%s",
                        _ah_price_shadow.entry_status,
                        _ah_price_shadow.side,
                        _ah_price_shadow.line,
                    )
            except Exception as _ah_price_shadow_error:
                logger.warning(
                    "       [AH-FwdEval:PriceShadow] snapshot failed (non-critical): %s",
                    _ah_price_shadow_error,
                )
            try:
                from backend.services.ah_forward_evaluation_service import (
                    capture_fwb_policy_shadow_snapshot,
                )
                _ah_fwb_shadow = capture_fwb_policy_shadow_snapshot(
                    self.db, match=match, result=result, market_odds=market_odds,
                )
                if _ah_fwb_shadow:
                    logger.info(
                        "       [AH-FwdEval:FwBShadow] entry=%s side=%s line=%s",
                        _ah_fwb_shadow.entry_status,
                        _ah_fwb_shadow.side,
                        _ah_fwb_shadow.line,
                    )
            except Exception as _ah_fwb_shadow_error:
                logger.warning(
                    "       [AH-FwdEval:FwBShadow] snapshot failed (non-critical): %s",
                    _ah_fwb_shadow_error,
                )
            try:
                from backend.services.ah_forward_evaluation_service import (
                    capture_best_bet_line_policy_shadow_snapshot,
                )
                _ah_bb_policy_shadow = capture_best_bet_line_policy_shadow_snapshot(
                    self.db, match=match, result=result, market_odds=market_odds,
                )
                if _ah_bb_policy_shadow:
                    logger.info(
                        "       [AH-FwdEval:BestBetLineShadow] entry=%s side=%s line=%s",
                        _ah_bb_policy_shadow.entry_status,
                        _ah_bb_policy_shadow.side,
                        _ah_bb_policy_shadow.line,
                    )
            except Exception as _ah_bb_policy_shadow_error:
                logger.warning(
                    "       [AH-FwdEval:BestBetLineShadow] snapshot failed (non-critical): %s",
                    _ah_bb_policy_shadow_error,
                )
            try:
                from backend.services.btts_forward_evaluation_service import capture_entry_snapshot
                from backend.services.btts_pit_shadow_service import (
                    capture_feature_snapshot,
                    capture_shadow_entry_snapshot,
                )

                _btts_features = capture_feature_snapshot(
                    self.db,
                    match=match,
                    poisson_data=result.get("poisson_probs"),
                )
                logger.info(
                    "       [BTTS-PIT] snapshot=%s status=%s",
                    _btts_features.id,
                    _btts_features.status,
                )
                _btts_eval = capture_entry_snapshot(
                    self.db, match=match, result=result, market_odds=market_odds,
                )
                if _btts_eval:
                    logger.info(
                        "       [BTTS-FwdEval] entry=%s direction=%s %s",
                        _btts_eval.entry_status,
                        _btts_eval.direction,
                        "quote_bound" if _btts_eval.entry_odds is not None else "quote_missing",
                    )
                _btts_shadow = capture_shadow_entry_snapshot(
                    self.db,
                    match=match,
                    production_result=result,
                    market_odds=market_odds,
                )
                if _btts_shadow:
                    logger.info(
                        "       [BTTS-PIT-Shadow] entry=%s direction=%s %s",
                        _btts_shadow.entry_status,
                        _btts_shadow.direction,
                        "quote_bound" if _btts_shadow.entry_odds is not None else "quote_missing",
                    )
            except Exception as _btts_eval_error:
                logger.warning("       [BTTS-FwdEval] entry snapshot failed (non-critical): %s", _btts_eval_error)

        # Evidence persistence can gate a market after the first validation.
        # Freeze the final ledger only once all displayed market states are final.
        if _aggressive_best_bet:
            validate_published(result, market_odds)
        if persist and not _analysis_only:
            try:
                from backend.services.best_bet_economics_service import capture_economic_shadow
                capture_economic_shadow(
                    self.db, match=match, result=result, market_odds=market_odds,
                    legacy_best_bet=_legacy_best_bet_for_economics,
                )
            except Exception as _bb_econ_err:
                logger.warning("       [BestBet-Econ] shadow snapshot failed (non-critical): %s", _bb_econ_err)

        # 10. Simpan best_bet ke kolom Match — HANYA bila persist=True.
        # BB selection is now handled by score system in market_service.py.
        # prediction_service only saves the result — no redundant gate logic.
        #
        # FIX isolasi backtest (audit kelas-1 #1): blok ini dulu di LUAR guard persist
        # → setiap run backtest/eksperimen menimpa Match.best_bet produksi (kolom yang
        # dibaca UI), termasuk MENGHAPUSNYA (best_bet=None) saat run itu tak menghasilkan
        # BB. Guard `if not persist` di langkah 9 hanya melindungi Prediction/AccuracyLog.
        # Cakupan jujur: ini menutup kebocoran di kolom Match dan MatchOdds.
        # Snapshot odds hanya dibaca; pengambilan/penulisan hidup di workflow
        # scrape pra-prediksi.
        import json as _json
        best_bet = result.get("best_bet")
        suppressed_best_bet = result.get("best_bet_suppressed")
        if persist:
            if not _analysis_only and best_bet and isinstance(best_bet, dict):
                match.best_bet = _json.dumps(best_bet, ensure_ascii=False)
                match.best_bet_suppressed = None
            else:
                match.best_bet = None
                match.best_bet_suppressed = (
                    _json.dumps(suppressed_best_bet, ensure_ascii=False)
                    if isinstance(suppressed_best_bet, dict)
                    else None
                )
            self.db.commit()
        else:
            # Jaring pengaman, bukan bagian dari perbaikan: pada run nyata session selalu
            # bersih di titik ini (writer lain commit sendiri). Yang benar-benar menutup
            # bug adalah guard `if persist:` di atas.
            # KONTRAK: rollback ini membuang SEMUA perubahan belum-commit di session —
            # termasuk milik caller. Caller yang menyiapkan baris sentinel wajib commit
            # dulu sebelum memanggil predict dengan persist=False.
            self.db.rollback()

        best_bet_str = ""
        if best_bet and isinstance(best_bet, dict):
            best_bet_str = f" | best_bet={best_bet.get('market')} {best_bet.get('selection')} ({best_bet.get('confidence')})"
        logger.info(f"       Saved {len(saved_types)} predictions: {saved_types}{best_bet_str}")

        # 11. Legacy WhoScored-only shadow.  Provider-neutral source-arbitration
        # evaluation below is authoritative whenever arbitration is active, so
        # do not create a misleading WS_DATA_UNAVAILABLE row for SofaScore-led
        # matches.
        if persist and not _analysis_only:
            try:
                from backend.core.eval.forward_eval import (
                    run_forward_eval_snapshot,
                    should_capture_legacy_whoscored_snapshot,
                )
                if should_capture_legacy_whoscored_snapshot(_source_arbitration):
                    run_forward_eval_snapshot(
                        match=match,
                        home_stats=home_stats,
                        away_stats=away_stats,
                        result=result,
                        market_odds=market_odds,
                        db=self.db,
                    )
                else:
                    logger.info(
                        "       [FwdEval] legacy WhoScored shadow skipped; "
                        "provider-neutral source-arbitration evaluation is active"
                    )
            except Exception as _fev_err:
                logger.warning(f"       [FwdEval] Snapshot failed (non-critical): {_fev_err}")

        # Immutable five-mode source evaluation. Shadow-only outputs never touch
        # Prediction, Match.best_bet, or market selection.
        _source_arbitration_eval: dict = {}
        if persist and _source_arbitration and not _analysis_only:
            try:
                from backend.services.source_arbitration_eval_service import (
                    freeze_source_arbitration_evaluation,
                )

                _source_arbitration_eval = freeze_source_arbitration_evaluation(
                    self.db,
                    prediction_service=self,
                    context=_source_arbitration,
                    match=match,
                    final_home_stats=home_stats,
                    final_away_stats=away_stats,
                    result=result,
                    persist=bool(persist),
                    backtest=bool(backtest),
                )
                if _source_arbitration_eval.get("status") == "FROZEN":
                    logger.info(
                        "       [SourceArbitration/Eval] group=%s rows=%s actual=%s sources=%s excluded=%s",
                        _source_arbitration_eval.get("evaluation_group_id"),
                        _source_arbitration_eval.get("rows"),
                        _source_arbitration_eval.get("actual_mode"),
                        (_source_arbitration.resolution.family_sources
                         if _source_arbitration.resolution else {}),
                        _source_arbitration_eval.get("excluded_modes"),
                    )
            except Exception as _source_eval_err:
                self.db.rollback()
                _source_arbitration_eval = {
                    "status": "ERROR",
                    "error": str(_source_eval_err)[:500],
                }
                logger.warning(
                    "       [SourceArbitration/Eval] freeze failed (non-critical): %s",
                    _source_eval_err,
                )

        # 12. Deteksi value bets (operasi di atas baris Prediction tersimpan → skip saat no-persist)
        value_bets = []
        if persist and _prediction_readiness.get("ready_for_value_bet"):
            try:
                value_bets = odds_service.detect_value_bets(match_id, self.db)
                if value_bets:
                    logger.info(f"       Value bets → {len(value_bets)} found: {[v.get('prediction_type') for v in value_bets]}")
            except Exception as e:
                logger.warning(f"Value bet detection failed (non-critical): {e}")
                value_bets = []
        elif persist:
            logger.info(
                "       Value bets skipped by readiness gate: "
                f"{_prediction_readiness.get('reason_codes', [])}"
            )

        # Inject data_quality ke feature_snapshot dan persist snapshots
        if _feature_snapshot:
            _feature_snapshot["data_quality"] = {
                "tier": _dq_obj.get("tier"),
                "issues": _dq_obj.get("issues", []),
                "lambda_source": _dq_obj.get("lambda_source", {}),
                "min_matches": _dq_obj.get("min_matches"),
                "has_xg": _dq_obj.get("has_xg"),
                "has_odds": _dq_obj.get("has_odds"),
                "nb_active": _dq_obj.get("nb_active"),
                "xg_evidence": _dq_obj.get("xg_evidence", {}),
                "xg_gate": _dq_obj.get("xg_gate", {}),
                "graph_audit_result": _audit_snapshot.get("graph_audit_result"),
                "prediction_audit_result": _audit_snapshot.get("prediction_audit_result"),
                "prediction_audit_policy": _audit_snapshot.get("prediction_audit_policy"),
                "hard_failures": _audit_snapshot.get("hard_failures", []),
                "blocking_failures": _audit_snapshot.get("blocking_failures", []),
                "advisory_failures": _audit_snapshot.get("advisory_failures", []),
                "warnings": _audit_snapshot.get("warnings", []),
                "ready_for_ui": _audit_snapshot.get("ready_for_ui"),
                "ready_for_prematch_analysis": _audit_snapshot.get("ready_for_prematch_analysis"),
            }
            _feature_snapshot["prediction_readiness"] = _prediction_readiness
            _feature_snapshot["best_bet_selection"] = {
                "status": _prediction_readiness.get("selection_status"),
                "candidate": _best_bet_before_readiness,
                "active": best_bet if isinstance(best_bet, dict) else None,
                "suppressed": suppressed_best_bet if isinstance(suppressed_best_bet, dict) else None,
            }

        # LLM signal snapshot
        _llm_snap: dict = {}
        try:
            from backend.core.prediction.snapshot_builder import build_llm_signal_snapshot
            _t1 = result.get("react_reasoning") or ""
            import re as _re
            _t1_1x2 = (_re.search(r"PICK:?\s*(Home|Away|Draw)", _t1, _re.I) or object()).__class__
            _parsed_1x2 = result.get("predictions", {}).get("1x2", {}).get("prediction_value") if isinstance(result.get("predictions"), dict) else None
            _parsed_ah = None
            _llm_snap = build_llm_signal_snapshot(
                model=self.model,
                parsed_1x2=_parsed_1x2,
                parsed_ah_side=_parsed_ah,
                enabled=use_llm_turn1,
            )
        except Exception:
            pass
        if _feature_snapshot:
            _feature_snapshot["llm_signal"] = _llm_snap

        # Lambda trace (shadow only — tidak mengubah final pick)
        _lambda_trace: dict = {}
        try:
            from backend.core.prediction.lambda_trace import build_lambda_trace
            _pp = result.get("poisson_probs") or {}
            # Research-only OffEff capture.  Its absence on historical rows is
            # intentionally treated as an exclusion by the PIT selector; this
            # does not alter prediction probability or economics.
            if _feature_snapshot and isinstance(_pp.get("offeff_pit_v1"), dict):
                _feature_snapshot["offeff_pit_v1"] = _pp["offeff_pit_v1"]
            _lt_lam_h = _pp.get("lambda_home")
            _lt_lam_a = _pp.get("lambda_away")
            _gf_v1 = (_feature_snapshot or {}).get("graph_features_v1", {})
            _lambda_trace = build_lambda_trace(
                match_id=match_id,
                legacy_lambda_home=float(_lt_lam_h) if _lt_lam_h else None,
                legacy_lambda_away=float(_lt_lam_a) if _lt_lam_a else None,
                graph_features=_gf_v1,
                mode="shadow",
                include_shadow_probabilities=True,
            )
            if _feature_snapshot:
                _feature_snapshot["lambda_trace_v1"] = _lambda_trace
        except Exception as _lt_err:
            logger.debug(f"       [LambdaTrace] failed (non-critical): {_lt_err}")
            if _feature_snapshot:
                _feature_snapshot["lambda_trace_v1"] = {"error": str(_lt_err)[:200], "available": False}

        # Shadow output
        _shadow: dict = {}
        try:
            from backend.core.prediction.snapshot_builder import build_shadow_output
            _mgr_avail = bool(_feature_snapshot.get("manager", {}).get("home_manager_name"))
            _fifa_avail = bool(_feature_snapshot.get("national_team", {}).get("home_fifa_rank"))
            _shadow = build_shadow_output(_player_join_report, _mgr_avail, _fifa_avail)
        except Exception:
            pass

        # Persist snapshots to Prediction rows (only when persist=True)
        if persist and _source_snapshot:
            try:
                from backend.core.prediction.snapshot_builder import persist_snapshots_to_predictions
                persist_snapshots_to_predictions(
                    self.db, match_id,
                    _source_snapshot, _feature_snapshot, _audit_snapshot,
                )
            except Exception as _sp_err:
                logger.warning(f"       [Snapshot] persist to DB failed (non-critical): {_sp_err}")

        # Persist research only after production rows and their snapshots have
        # committed, so a missing shadow schema cannot roll back a prediction.
        if persist and not backtest and _domestic_cup_strength_shadow is not None:
            try:
                from backend.services.domestic_cup_strength_shadow_service import (
                    persist_strength_shadow,
                )
                from backend.services.match_competition_context import RESOLVER_VERSION
                persist_strength_shadow(
                    self.db,
                    prediction_id=llm_budget_id,
                    match=match,
                    shadow=_domestic_cup_strength_shadow,
                    context_resolver_version=RESOLVER_VERSION,
                )
            except Exception as _cup_shadow_persist_err:
                self.db.rollback()
                logger.warning(
                    "       [CupStrengthShadow] persist failed (production unaffected): %s",
                    _cup_shadow_persist_err,
                )

        if (
            persist
            and not backtest
            and _domestic_cup_match_state_shadow is not None
            and _domestic_cup_match_state_shadow.get("status") != "DISABLED"
        ):
            try:
                from backend.services.domestic_cup_match_state_shadow_service import (
                    persist_match_state_shadow,
                )
                persist_match_state_shadow(
                    self.db,
                    prediction_id=llm_budget_id,
                    match=match,
                    shadow=_domestic_cup_match_state_shadow,
                )
            except Exception as _cup_state_shadow_persist_err:
                self.db.rollback()
                logger.warning(
                    "       [CupMatchStateShadow] persist failed (production unaffected): %s",
                    _cup_state_shadow_persist_err,
                )

        if (
            persist
            and not backtest
            and not _analysis_only
            and isinstance(_domestic_cup_policy, dict)
        ):
            try:
                from backend.services.domestic_cup_policy_service import (
                    persist_policy_decision,
                )
                persist_policy_decision(
                    self.db,
                    prediction_id=llm_budget_id,
                    match=match,
                    decision=_domestic_cup_policy,
                )
            except Exception as _cup_policy_persist_err:
                self.db.rollback()
                logger.warning(
                    "       [DomesticCupPolicy] decision persist failed "
                    "(prediction retained): %s",
                    _cup_policy_persist_err,
                )

        if (
            persist
            and not backtest
            and not _analysis_only
            and _uefa_competition_state is not None
            and _uefa_phase_policy is not None
            and isinstance(result.get("poisson_probs"), dict)
        ):
            try:
                from backend.services.uefa_phase_policy_service import (
                    persist_uefa_phase_decision,
                )
                _runtime_policy = (
                    result["poisson_probs"].get("uefa_phase_policy")
                    or dict(_uefa_phase_policy)
                )
                persist_uefa_phase_decision(
                    self.db,
                    prediction_id=llm_budget_id,
                    match=match,
                    match_state=_uefa_competition_state.to_dict(),
                    policy=_runtime_policy,
                    poisson_data=result["poisson_probs"],
                    captured_at=_availability_cutoff,
                )
            except Exception as _uefa_policy_persist_err:
                self.db.rollback()
                logger.warning(
                    "       [UefaPhasePolicy] decision persist failed "
                    "(prediction retained): %s",
                    _uefa_policy_persist_err,
                )

        out = {
            "match_id": match_id,
            "home_team": match.home_team,
            "away_team": match.away_team,
            "league": match.league,
            "match_date": match.match_date.isoformat() if match.match_date else None,
            "predictions_saved": saved_types,
            "summary": result.get("summary"),
            "predictions": self._extract_predictions(result),
            "best_bet": best_bet,
            "best_bet_suppressed": suppressed_best_bet,
            # Jejak keputusan best-bet. `out` dirakit kunci-per-kunci dari
            # `result`, dan keempat kunci ini tak pernah ikut disalin — sehingga
            # diagnostik yang SUDAH dihitung (kandidat, status ekonomi per
            # market, alasan abstain) tak pernah sampai ke pemanggil dan NO_BET
            # tampak tanpa sebab. Terukur di match 46440: log mencetak
            # `arm=deepseek status=DEEPSEEK_PENDING` sementara respons tak punya
            # `best_bet_economics` sama sekali.
            "best_bet_economics": result.get("best_bet_economics"),
            "best_bet_selector": result.get("best_bet_selector"),
            "best_bet_selection_status": result.get("best_bet_selection_status"),
            "deepseek_best_bet": result.get("deepseek_best_bet"),
            # Respons harus bisa menjelaskan KEPUTUSANNYA, bukan cuma hasilnya.
            # `out` adalah dict TERKURASI (bukan `result`), jadi kunci policy
            # agresif harus di-forward eksplisit — tanpa ini pembaca API tak
            # bisa membedakan no-bet karena tak ada kuotasi, karena EV negatif,
            # atau karena policy-nya memang tidak aktif.
            "best_bet_policy_version": result.get("best_bet_policy_version"),
            "best_bet_coverage": result.get("best_bet_coverage"),
            "best_bet_observability": result.get("best_bet_observability"),
            "model_used": self.model,
            "has_odds": market_odds is not None,
            "value_bets": value_bets,
            "react_reasoning": result.get("react_reasoning"),
            "prediction_mode": result.get("prediction_mode", "single_shot"),
            "analysis_only": _analysis_only,
            "analysis_only_reason": result.get("analysis_only_reason"),
            "temporal": _temporal,
            "llm_budget": result.get("llm_budget"),
            "poisson_probs": result.get("poisson_probs"),
            "data_quality": _dq_obj,
            "player_module": player_module,   # Tahap 1: report-only (λ tak disentuh)
            "absence_ownership": _absence_ownership,
            "l5_debug": self._assess_l5(home_stats, away_stats, match.league,
                                        runtime=result.get("poisson_probs")),
            # Graph snapshot outputs (observability only, tidak ubah pick)
            "source_snapshot": _source_snapshot,
            "feature_snapshot": _feature_snapshot,
            "audit_snapshot": _audit_snapshot,
            "prediction_readiness": _prediction_readiness,
            "graph_readiness": {
                "ready": not _audit_snapshot.get("blocking_failures", _audit_snapshot.get("hard_failures", [])),
                "warnings": _audit_snapshot.get("warnings", []),
            },
            "shadow_notes": _shadow,
            "lambda_trace": _lambda_trace,
            "source_arbitration": (
                _source_arbitration.to_dict()
                if _source_arbitration
                else {
                    "policy_version": "team_stats_source_policy_v2",
                    "production_selected": False,
                    "reason_codes": ["ARBITRATION_RUNTIME_ERROR"],
                    "error": _source_arbitration_error,
                }
                if _source_arbitration_error
                else None
            ),
            "source_arbitration_eval": _source_arbitration_eval,
            "domestic_cup_input_scope": _input_scope_payload,
            "domestic_cup_strength_shadow": _domestic_cup_strength_shadow,
            "domestic_cup_match_state": (
                _domestic_cup_match_state.to_dict()
                if _domestic_cup_match_state else None
            ),
            "domestic_cup_match_state_shadow": _domestic_cup_match_state_shadow,
            "domestic_cup_policy": _domestic_cup_policy,
            "competition_match_state": (
                _uefa_competition_state.to_dict()
                if _uefa_competition_state is not None else None
            ),
            "uefa_phase_policy": (
                (result.get("poisson_probs") or {}).get("uefa_phase_policy")
                or (dict(_uefa_phase_policy) if _uefa_phase_policy is not None else None)
            ),
        }
        _dq = out["data_quality"]
        logger.info(
            f"       DataQuality → {_dq['tier'].upper()} | λ:{_dq['lambda_source']['home']}/"
            f"{_dq['lambda_source']['away']} mp_min={_dq['min_matches']} "
            f"odds={'✓' if _dq['has_odds'] else '✗'} xg={'✓' if _dq['has_xg'] else '✗'}"
            + " | " + " ".join(
                f"{side}_xg_n={evidence['sample_matches']}/{evidence['score_matches']} "
                f"age_days={evidence['age_days']}"
                for side, evidence in _dq["xg_evidence"].items()
            )
            + (f" | issues: {'; '.join(_dq['issues'])}" if _dq["issues"] else "")
        )

        if _v32_mirror_enabled and _v32_mirror_input is not None:
            try:
                from backend.services.deepseek_v32_shadow_service import schedule_v32_shadow_observation
                _production_diag = result.get("production_canary") or {}
                schedule_v32_shadow_observation(
                    request={
                        **_v32_mirror_input,
                        "prediction_id": llm_budget_id,
                        "match_id": match.id,
                        "production_assignment": str(
                            _production_diag.get("assigned_arm")
                            or ((_production_diag.get("assignment") or {}).get("assigned_arm"))
                            or "CONTROL"
                        ),
                        # Deliberately omitted from provider/persistence.  The
                        # mirror has no interface for production economics.
                    },
                    budget=_prediction_llm_budget,
                    config=_v32_mirror_config,
                )
                logger.info(
                    "[V3.2-Shadow] scheduled prediction_id=%s match_id=%s production_effect=NONE",
                    llm_budget_id, match.id,
                )
            except Exception as _v32_schedule_exc:
                logger.warning(
                    "[V3.2-Shadow] schedule failed after production publish (non-critical): %s",
                    _v32_schedule_exc,
                )

        # 12. Backtest: langsung evaluasi vs hasil aktual
        if backtest and not _analysis_only and match.home_score is not None and match.away_score is not None:
            bt = self._evaluate_backtest(match_id, match, result=None if persist else result)
            out["backtest"] = bt
            tag = f"[{match.home_team} vs {match.away_team}]"
            logger.info(
                f"  [Backtest] {tag} skor aktual {bt['actual_score']} | "
                f"{bt['correct']}/{bt['evaluable']} benar ({bt['accuracy_pct']}%)"
            )

        return out

    def predict_batch(self, days_ahead: int = 3, league: str | None = None) -> dict:
        """
        Predict semua upcoming matches dalam X hari ke depan.
        """
        cutoff = datetime.utcnow() + timedelta(days=days_ahead)
        query = self.db.query(Match).filter(
            Match.status == "scheduled",
            Match.match_date <= cutoff,
        )
        if league:
            query = query.filter(Match.league == league)

        matches = query.order_by(Match.match_date.asc()).all()

        if not matches:
            return {"message": "No upcoming matches found", "processed": 0}

        results = []
        errors = []

        for match in matches:
            try:
                result = self.predict_by_match_id(match.id)
                if "error" in result:
                    errors.append({"match_id": match.id, "error": result["error"]})
                else:
                    results.append({
                        "match_id": match.id,
                        "match": f"{match.home_team} vs {match.away_team}",
                        "predictions_saved": result["predictions_saved"],
                    })
            except Exception as e:
                logger.error(f"Error predicting match {match.id}: {e}")
                errors.append({"match_id": match.id, "error": str(e)})

        return {
            "processed": len(results),
            "errors": len(errors),
            "results": results,
            "error_details": errors,
        }

    def _write_turn1_vote_snapshot(self, match: Match, vote: dict, *, mode: str) -> None:
        """Tulis satu baris APPEND-ONLY distribusi vote Turn 1 (shadow).

        `kickoff_at` disalin saat tulis (pola AiPanelSuggestionSnapshot /
        MatchContextBriefSnapshot) supaya guard point-in-time saat evaluasi nanti tak
        bergantung baris `matches` yang bisa berubah belakangan.

        Baris ber-`error` TETAP ditulis — kegagalan sampling adalah data (rasio gagal
        ikut terukur), bukan sesuatu yang dibuang diam-diam. Kriteria promosi
        pre-registered ada di docstring Turn1VoteSnapshot.
        """
        from backend.models.database import Turn1VoteSnapshot

        counts = vote.get("counts") or {}
        row = Turn1VoteSnapshot(
            match_id=match.id,
            generated_at=datetime.now(),
            kickoff_at=match.match_date,
            league=match.league,
            mode=mode,
            model=self.model,
            n_samples=vote.get("n_samples") or 0,
            temperature=vote.get("temperature"),
            n_failed=vote.get("n_failed") or 0,
            canonical_pick=vote.get("canonical_pick"),
            canonical_conviction=vote.get("canonical_conviction"),
            canonical_conv_src=vote.get("canonical_conv_src"),
            vote_home=counts.get("Home", 0),
            vote_draw=counts.get("Draw", 0),
            vote_away=counts.get("Away", 0),
            vote_share=vote.get("vote_share"),
            mapped_conviction=vote.get("mapped_conviction"),
            error=vote.get("error"),
        )
        self.db.add(row)
        self.db.commit()

    @staticmethod
    def _schedule_consensus_snapshot(match: Match, future, *, mode: str,
                                     treatment_identity: dict | None = None) -> None:
        """Persist an asynchronous probe with its own DB session."""
        from backend.models.database import SessionLocal
        match_data = {
            "id": match.id,
            "match_date": match.match_date,
            "league": match.league,
        }

        def _persist(done_future) -> None:
            db = SessionLocal()
            try:
                try:
                    vote = done_future.result()
                except Exception as exc:  # defensive: probe should already capture failures
                    vote = {"error": str(exc), "n_samples": 0, "n_failed": 0}
                from backend.models.database import Turn1VoteSnapshot
                counts = vote.get("counts") or {}
                db.add(Turn1VoteSnapshot(
                    match_id=match_data["id"], generated_at=datetime.now(),
                    kickoff_at=match_data["match_date"], league=match_data["league"],
                    mode=mode, model=vote.get("model"), n_samples=vote.get("n_samples") or 0,
                    temperature=vote.get("temperature"), n_failed=vote.get("n_failed") or 0,
                    canonical_pick=vote.get("canonical_pick"),
                    canonical_conviction=vote.get("canonical_conviction"),
                    canonical_conv_src=vote.get("canonical_conv_src"),
                    vote_home=counts.get("Home", 0), vote_draw=counts.get("Draw", 0),
                    vote_away=counts.get("Away", 0), vote_share=vote.get("vote_share"),
                    mapped_conviction=vote.get("mapped_conviction"), error=vote.get("error"),
                ))
                # The consensus probe is asynchronous, so the synchronous
                # canonical audit was necessarily written before its P3 attempts
                # completed.  Append a terminal budget audit rather than mutating
                # that historical row; this keeps a complete per-prediction
                # attempt ledger while preserving append-only provenance.
                _budget = vote.get("llm_budget")
                if isinstance(_budget, dict):
                    from backend.models.database import LLMRuntimeAuditSnapshot
                    from backend.services.llm_observability_service import persist_budget_observability
                    # This replays the shared append-only ledger after the P3
                    # work completes. Existing canonical rows are deduplicated
                    # by attempt/logical IDs; the probe remains a separately
                    # queryable consensus_probe cost, never hidden in Turn 1.
                    persist_budget_observability(db, budget_snapshot=_budget, treatment_identity=treatment_identity)
                    db.add(LLMRuntimeAuditSnapshot(
                        match_id=match_data["id"], generated_at=datetime.now(),
                        kickoff_at=match_data["match_date"], league=match_data["league"],
                        model=vote.get("model"), policy_version="prediction_llm_budget_v1",
                        prompt_version="turn1_v2", schema_version="turn1_contract_v1",
                        status=_budget.get("status") or "UNKNOWN",
                        detail="asynchronous consensus-probe terminal budget audit",
                        runtime_json={
                            "prediction_llm_budget": _budget,
                            "purpose": "consensus_probe",
                            "probe_error": vote.get("error"),
                        },
                    ))
                db.commit()
                logger.info("[Consensus-Probe] snapshot persisted match=%s", match_data["id"])
            except Exception as exc:
                db.rollback()
                logger.warning("[Consensus-Probe] snapshot gagal (non-critical): %s", exc)
            finally:
                db.close()

        future.add_done_callback(_persist)

    def _write_llm_runtime_audit(self, match: Match, runtime: dict, *, result: dict) -> None:
        """Persist provider provenance even when prediction is deferred."""
        from backend.models.database import LLMRuntimeAuditSnapshot
        try:
            # Case 6: persist physical attempts, logical calls, and the frozen
            # prediction aggregate from the budget ledger.  Observational only.
            from backend.services.llm_observability_service import persist_budget_observability
            _treatment_identity = (result.get("llm_1x2_policy") or {}).get("treatment_identity")
            persist_budget_observability(
                self.db, budget_snapshot=result.get("llm_budget"), treatment_identity=_treatment_identity,
            )
            row = LLMRuntimeAuditSnapshot(
                match_id=match.id,
                generated_at=datetime.now(),
                kickoff_at=match.match_date,
                league=match.league,
                model=self.model,
                policy_version=runtime.get("policy_version") or "deepseek_runtime_v1",
                prompt_version=runtime.get("prompt_version") or "turn1_v2",
                schema_version=runtime.get("schema_version") or "turn1_contract_v1",
                status=runtime.get("status") or "UNKNOWN",
                detail=runtime.get("detail"),
                input_fingerprint=runtime.get("input_fingerprint"),
                attempt=runtime.get("attempt"),
                latency_ms=runtime.get("latency_ms"),
                runtime_json={**runtime, "prediction_llm_budget": result.get("llm_budget")},
                treatment_identity_json=_treatment_identity,
            )
            self.db.add(row)
            self.db.commit()
        except Exception as exc:
            self.db.rollback()
            logger.warning("[LLM-Runtime] audit snapshot gagal (non-critical): %s", exc)

    def _write_llm_counterfactual_snapshot(self, match: Match, result: dict) -> None:
        """Freeze legacy, Python-base, and bounded 1X2 arms point-in-time."""
        from backend.models.database import LLMPolicyCounterfactualSnapshot
        cf = result.get("llm_counterfactual") or {}
        baseline = cf.get("python_base_1x2") or cf.get("baseline_1x2")
        bounded = cf.get("bounded_1x2") or cf.get("deepseek_1x2")
        legacy = cf.get("legacy_1x2")
        if not isinstance(baseline, dict) or not isinstance(bounded, dict):
            return
        try:
            entry_odds = bounded.get("entry_odds")
            # A frozen 1X2 paired-prediction row is scientifically evaluable
            # without an executable quote.  Exact-quote requirements belong to
            # the separate Case 2 market-candidate cohort.  Requiring
            # ``entry_odds`` here silently discarded odds-blinded/context-only
            # 1X2 observations from the primary research denominator.
            eligible = bool(match.match_date)
            policy = result.get("llm_1x2_policy") or {}
            _treatment = dict(policy.get("treatment_identity") or {})
            _collection = dict(result.get("shadow_collection") or {})
            if _collection.get("assigned"):
                _treatment = dict(_collection.get("treatment") or _treatment)
            _treatment.update({
                "evidence_contract_version": "strict_evidence_v1",
                "evidence_snapshot_id": policy.get("evidence_snapshot_id"),
                "evidence_mode": policy.get("evidence_mode"),
                "odds_mode": policy.get("evidence_odds_mode"),
            })
            _integrity = dict(cf.get("integrity") or {})
            _generated_at = datetime.now()
            _pit_provenance = dict(result.get("historical_pit_provenance") or {})
            _pit_unknown = _pit_provenance.get("teamstats_status") == "PIT_PROVENANCE_UNKNOWN"
            _collection_exclusion = None
            if _collection.get("assigned"):
                if _collection.get("runtime_identity_status") != "VALID":
                    _collection_exclusion = str(_collection.get("runtime_identity_status"))
                elif result.get("llm_status") != "AVAILABLE":
                    _collection_exclusion = "LLM_" + str(result.get("llm_status") or "UNAVAILABLE")
                elif (result.get("llm_1x2_context_assessment") or {}).get("validation_status") != "VALID":
                    _collection_exclusion = "EVIDENCE_" + str((result.get("llm_1x2_context_assessment") or {}).get("validation_status") or "UNAVAILABLE")
            _integrity.update({
                "snapshot_point_in_time_valid": bool(match.match_date and _generated_at < match.match_date and not _pit_unknown),
                "lookahead_violation": bool(match.match_date and _generated_at >= match.match_date),
                "evaluation_eligible": bool(eligible and not _pit_unknown and not _collection_exclusion),
                "pit_provenance_status": _pit_provenance.get("teamstats_status", "NOT_RECORDED"),
                "python_baseline_identity": dict(cf.get("python_baseline_identity") or {}),
                "shadow_collection": _collection or None,
                "shadow_collection_exclusion": _collection_exclusion,
            })
            row = LLMPolicyCounterfactualSnapshot(
                match_id=match.id,
                generated_at=_generated_at,
                kickoff_at=match.match_date,
                league=match.league,
                policy_version=policy.get("policy_version", "llm_1x2_bounded_v1"),
                model=self.model,
                eligible=bool(eligible and not _pit_unknown and not _collection_exclusion),
                exclusion_reason=(_collection_exclusion or ("PIT_PROVENANCE_UNKNOWN" if _pit_unknown else None if eligible else "MISSING_KICKOFF")),
                baseline_json=baseline,
                deepseek_json=bounded,
                legacy_json=legacy if isinstance(legacy, dict) else None,
                bounded_json=bounded,
                mode=policy.get("mode"),
                production_arm=policy.get("production_arm"),
                canary_assigned=policy.get("canary_assigned"),
                treatment_identity_json=_treatment,
                integrity_json=_integrity,
                evidence_context_json={
                    "policy": {
                        "raw_turn1_signal_status": policy.get("raw_turn1_signal_status"),
                        "evidence_context_status": policy.get("evidence_context_status"),
                        "evidence_context_policy_effect": policy.get("evidence_context_policy_effect"),
                        "evidence_snapshot_id": policy.get("evidence_snapshot_id"),
                        "shadow_collection": _collection or None,
                    },
                    "assessment": result.get("llm_1x2_context_assessment"),
                },
                entry_odds=entry_odds,
            )
            self.db.add(row)
            self.db.commit()
        except Exception as exc:
            self.db.rollback()
            logger.warning("[LLM-Counterfactual] snapshot gagal (non-critical): %s", exc)

    def _write_paper_trading_snapshot(self, match: Match, result: dict, *, prediction_id: str | None) -> None:
        """Persist a hypothetical arm without touching published predictions.

        The unique immutable id makes prediction retries idempotent.  Settlement
        is intentionally deferred until final scores exist; no money/execution
        object is ever created by this path.
        """
        experiment = result.get("paper_trading_experiment") or {}
        if experiment.get("status") != "PAPER_EXPERIMENTAL_AVAILABLE":
            return
        if experiment.get("real_money_execution") is not False:
            logger.error("[PaperTrading] EXECUTION_BOUNDARY_VIOLATION; refusing snapshot")
            return
        try:
            from backend.core.paper_trading_experiment import paper_snapshot_id
            from backend.models.database import PaperTradingExperimentSnapshot
            treatment_id = str(experiment["treatment_id"])
            snapshot_id = paper_snapshot_id(
                match_id=match.id, treatment_id=treatment_id,
                evidence_snapshot_id=experiment.get("evidence_snapshot_id"),
            )
            if self.db.query(PaperTradingExperimentSnapshot).filter_by(snapshot_id=snapshot_id).one_or_none():
                return
            self.db.add(PaperTradingExperimentSnapshot(
                snapshot_id=snapshot_id,
                prediction_id=prediction_id,
                match_id=match.id,
                treatment_id=treatment_id,
                source_evidence_treatment_id=experiment.get("source_evidence_treatment_id"),
                kickoff_at=match.match_date,
                status=str(experiment["status"]),
                real_money_execution=False,
                control_json=dict(experiment.get("python_base") or {}),
                treatment_json=dict(experiment.get("llm_adjusted") or {}),
                integrity_json={
                    "policy_effect": experiment.get("policy_effect"),
                    "adjustment_reason": experiment.get("adjustment_reason"),
                    "llm_signal": experiment.get("llm_signal"),
                    "applied_delta": experiment.get("applied_delta"),
                    "max_probability_delta": experiment.get("max_probability_delta"),
                    "state_adjustment_scope": experiment.get("state_adjustment_scope"),
                    "evidence_snapshot_id": experiment.get("evidence_snapshot_id"),
                    "real_money_execution": False,
                },
            ))
            self.db.commit()
        except Exception as exc:
            self.db.rollback()
            logger.warning("[PaperTrading] snapshot gagal (non-critical): %s", exc)

    def _write_production_canary_snapshot(self, match: Match, result: dict, *, prediction_id: str | None) -> None:
        """Persist both assigned arms without creating an execution capability."""
        diagnostic = result.get("production_canary") or {}
        assignment = diagnostic.get("assignment") or {}
        treatment_id = str(diagnostic.get("treatment_id") or assignment.get("treatment_id") or "")
        assignment_version = str(assignment.get("assignment_version") or "")
        if not treatment_id or not assignment_version:
            return
        if diagnostic.get("real_money_execution") is not False:
            logger.error("[ProductionCanary] EXECUTION_BOUNDARY_VIOLATION; refusing snapshot")
            return
        try:
            from backend.core.production_early_canary import canary_assignment_id, canary_observation_id
            from backend.models.database import LLMProductionCanarySnapshot

            if not prediction_id:
                logger.error("[ProductionCanary] PREDICTION_ID_REQUIRED_FOR_CANARY_OBSERVATION")
                return
            observation_id = canary_observation_id(
                prediction_id=prediction_id, treatment_id=treatment_id,
                assignment_version=assignment_version,
            )
            assignment_id = canary_assignment_id(
                cohort_key=match.id, treatment_id=treatment_id,
                assignment_version=assignment_version,
                assignment_salt=str(assignment.get("assignment_salt") or ""),
            )
            if self.db.query(LLMProductionCanarySnapshot).filter_by(observation_id=observation_id).one_or_none():
                return
            control = copy.deepcopy(diagnostic.get("control") or {})
            treatment = copy.deepcopy(diagnostic.get("treatment") or {}) or None
            self.db.add(LLMProductionCanarySnapshot(
                snapshot_id=observation_id, observation_id=observation_id,
                assignment_id=assignment_id, prediction_id=prediction_id, match_id=match.id,
                treatment_id=treatment_id, kickoff_at=match.match_date,
                assigned_arm=str(diagnostic.get("assigned_arm") or "CONTROL"),
                assignment_version=assignment_version,
                assignment_salt=str(assignment.get("assignment_salt") or ""),
                assignment_hash=str(assignment.get("assignment_hash") or ""),
                assignment_bucket=assignment.get("bucket"),
                status=str(diagnostic.get("status") or "UNAVAILABLE"),
                llm_effect=str(diagnostic.get("llm_effect") or "NONE"),
                fallback_reason=diagnostic.get("reason"), real_money_execution=False,
                control_json=control,
                treatment_json=treatment,
                integrity_json={
                    "prediction_authority": diagnostic.get("prediction_authority"),
                    "llm_treatment_status": diagnostic.get("llm_treatment_status"),
                    "probability_delta": diagnostic.get("probability_delta"),
                    "applied_delta": diagnostic.get("applied_delta"),
                    "max_probability_delta": diagnostic.get("max_probability_delta"),
                    "global_max_probability_delta": diagnostic.get("global_max_probability_delta"),
                    "mutation_cap_basis": diagnostic.get("mutation_cap_basis"),
                    "novel_evidence_count": diagnostic.get("novel_evidence_count"),
                    "corroborative_evidence_count": diagnostic.get("corroborative_evidence_count"),
                    "evidence_categories": diagnostic.get("evidence_categories") or [],
                    "evidence_regime": diagnostic.get("evidence_regime"),
                    "llm_signal": diagnostic.get("llm_signal"),
                    "signal_status": diagnostic.get("signal_status"),
                    "provider_status": diagnostic.get("provider_status"),
                    "treatment_eligible": diagnostic.get("treatment_eligible"),
                    "treatment_exposure": diagnostic.get("treatment_exposure"),
                    "exposure_reason": diagnostic.get("exposure_reason"),
                    "evidence_snapshot_id": diagnostic.get("evidence_snapshot_id"),
                    "claims": diagnostic.get("claims") or [],
                    "treatment_identity": diagnostic.get("treatment_identity") or {},
                    "real_money_execution": False,
                },
            ))
            self.db.commit()
        except Exception as exc:
            self.db.rollback()
            logger.warning("[ProductionCanary] snapshot gagal (non-critical): %s", exc)

    def _write_llm_market_candidate_snapshots(self, match: Match, result: dict) -> None:
        from backend.models.database import LLMMarketCandidateSnapshot
        rows = result.get("llm_market_candidates") or []
        if not isinstance(rows, list):
            return
        try:
            for row in rows:
                candidate = row.get("candidate") or {}
                assessment = row.get("raw") or {}
                if not candidate.get("candidate_id"):
                    continue
                _treatment = dict((result.get("llm_1x2_policy") or {}).get("treatment_identity") or {})
                _evidence_snapshot = row.get("evidence_snapshot") or {}
                _treatment.update({
                    "evidence_contract_version": "strict_evidence_v1",
                    "evidence_snapshot_id": _evidence_snapshot.get("evidence_snapshot_id"),
                    "evidence_mode": _evidence_snapshot.get("mode"),
                    "odds_mode": _evidence_snapshot.get("odds_mode"),
                })
                self.db.add(LLMMarketCandidateSnapshot(
                    match_id=match.id,
                    candidate_id=candidate["candidate_id"],
                    market=candidate.get("market", ""),
                    candidate_json=candidate,
                    evidence_snapshot_json=_evidence_snapshot or None,
                    assessment_json={**assessment, "policy_effect": row.get("policy_effect"), "freshness": row.get("freshness")},
                    validation_status=row.get("validation_status", "UNKNOWN"),
                    treatment_identity_json=_treatment,
                ))
            self.db.commit()
        except Exception as exc:
            self.db.rollback()
            logger.warning("[LLM-MarketCandidate] snapshot gagal (non-critical): %s", exc)

    def check_accuracy(self) -> dict:
        """
        Bandingkan prediksi yang sudah ada dengan hasil aktual.
        Update accuracy_log.

        Baris yang sudah ada DILEWATI selama skornya tak berubah — itu jalur cepat
        dan tetap jadi perilaku normal. Yang berubah 2026-08-07: skor yang dipakai
        saat verdict dihitung kini DISIMPAN (`home/away_score_at_check`), sehingga
        skor yang berubah belakangan bisa TERDETEKSI dan baris basi diperbaiki.

        Sebabnya nyata, bukan hipotetis: 83 baris (33 laga, Maret 2026) verdict-nya
        dihitung terhadap skor **0-0 palsu** (residu bug "laga ditunda tersimpan
        sebagai finished 0-0"). Hasil aslinya masuk belakangan, tapi karena fungsi
        ini melewati setiap prediksi yang sudah punya baris log, verdict basi itu
        jadi PERMANEN. Arah biasnya sistematis: 0-0 palsu membuat `BTTS No`,
        `Under`, dan `Draw` tampak benar.

        DUA hal yang SENGAJA tidak dilakukan:

        1. **Tidak menghitung ulang baris legacy (`*_at_check` NULL).** Skornya
           di-backfill dengan skor saat ini TANPA menyentuh `was_correct`. Menghitung
           ulang akan menghakimi korpus lama dengan aturan evaluator HARI INI —
           mencampur "skor berubah" (harus diperbaiki) dengan "aturan berubah" (tak
           boleh surut). Baris legacy yang sudah terlanjur basi ditangani sekali oleh
           `backend/tools/repair_stale_accuracy_log.py`, bukan di sini.
        2. **Tidak menulis bila verdict-nya sama.** Skor berubah tapi verdict tetap
           (mis. 1-0 → 2-0 untuk pick Home) hanya memutakhirkan skor tersimpan;
           `checked_at` tak digeser supaya waktu penetapan verdict tetap jujur.
        """
        finished_matches = (
            self.db.query(Match)
            .filter(Match.status == "finished", Match.home_score.isnot(None))
            .all()
        )

        checked = 0
        correct = 0
        backfilled = 0   # baris legacy yang skornya baru direkam (verdict TAK disentuh)
        rescored = 0     # baris basi yang verdict-nya diperbaiki karena skor berubah

        for match in finished_matches:
            predictions = (
                self.db.query(Prediction)
                .filter(Prediction.match_id == match.id)
                .all()
            )
            for pred in predictions:
                # Skip jika sudah dicek
                existing_log = (
                    self.db.query(AccuracyLog)
                    .filter(AccuracyLog.prediction_id == pred.id)
                    .first()
                )
                if existing_log:
                    _stored_h = existing_log.home_score_at_check
                    _stored_a = existing_log.away_score_at_check
                    if _stored_h is None or _stored_a is None:
                        # Legacy: skor saat evaluasi tak terekam. Backfill supaya
                        # perubahan BERIKUTNYA terdeteksi — tapi JANGAN hitung ulang
                        # (lihat docstring: itu akan menghakimi korpus lama dengan
                        # aturan evaluator hari ini).
                        existing_log.home_score_at_check = match.home_score
                        existing_log.away_score_at_check = match.away_score
                        backfilled += 1
                    elif (_stored_h, _stored_a) != (match.home_score, match.away_score):
                        # Skor BERUBAH sejak verdict dihitung → verdict basi.
                        _new = self._evaluate_prediction(match, pred)
                        if _new != existing_log.was_correct:
                            logger.info(
                                f"[CheckAccuracy] verdict basi diperbaiki: pred={pred.id} "
                                f"({pred.prediction_type} {pred.prediction_value}) "
                                f"skor {_stored_h}-{_stored_a} → {match.home_score}-{match.away_score}, "
                                f"was_correct {existing_log.was_correct} → {_new}"
                            )
                            existing_log.was_correct = _new
                            existing_log.checked_at = datetime.utcnow()
                            rescored += 1
                        existing_log.home_score_at_check = match.home_score
                        existing_log.away_score_at_check = match.away_score
                    if existing_log.was_correct:
                        correct += 1
                    checked += 1
                    continue

                was_correct = self._evaluate_prediction(match, pred)
                log = AccuracyLog(
                    prediction_id=pred.id,
                    was_correct=was_correct,
                    checked_at=datetime.utcnow(),
                    home_score_at_check=match.home_score,
                    away_score_at_check=match.away_score,
                )
                self.db.add(log)
                checked += 1
                if was_correct:
                    correct += 1

        self.db.commit()

        accuracy = round(correct / checked, 3) if checked > 0 else None
        return {
            "checked": checked,
            "correct": correct,
            "accuracy": accuracy,
            "accuracy_pct": f"{accuracy * 100:.1f}%" if accuracy else "N/A",
            # Dilaporkan TERPISAH: `rescored` adalah alarm (verdict tersimpan pernah
            # salah), `backfilled` cuma higienitas sekali-jalan. Menggabungkannya akan
            # menenggelamkan alarm itu di bawah ribuan backfill legacy.
            "backfilled": backfilled,
            "rescored": rescored,
        }

    # ─── Private helpers ──────────────────────────────────────────────────────

    def _persist_absence_ownership_audit(
        self,
        *,
        match_id: int,
        prediction_run_id: str,
        home_team: str,
        away_team: str,
        audit: dict,
    ) -> None:
        """Append the per-event owner decision for this prediction run."""
        from backend.models.database import AbsenceOwnershipSnapshot

        for side, team_name in (("home", home_team), ("away", away_team)):
            for event in audit.get(side) or []:
                absence_id = str(event.get("absence_id") or "")
                if not absence_id:
                    raise ValueError("ABSENCE_ID_REQUIRED_FOR_AUDIT")
                exists = self.db.query(AbsenceOwnershipSnapshot.id).filter(
                    AbsenceOwnershipSnapshot.prediction_run_id == str(prediction_run_id),
                    AbsenceOwnershipSnapshot.absence_id == absence_id,
                ).first()
                if exists:
                    continue
                self.db.add(AbsenceOwnershipSnapshot(
                    prediction_run_id=str(prediction_run_id),
                    match_id=match_id,
                    team_name=team_name,
                    side=side,
                    absence_id=absence_id,
                    player_id=(str(event.get("player_id")) if event.get("player_id") else None),
                    source=str(event.get("source") or "unknown"),
                    recognized_by_legacy=bool(event.get("recognized_by_legacy")),
                    recognized_by_player_module=bool(event.get("recognized_by_player_module")),
                    lambda_owner=str(event.get("lambda_owner") or "NONE"),
                    applied_effect=event.get("applied_effect"),
                    skipped_duplicate=bool(event.get("skipped_duplicate")),
                    audit_json=event,
                ))
        self.db.commit()

    def _apply_missing_player_adjustment(
        self,
        home_stats: dict,
        away_stats: dict,
        home_missing: list[dict],
        away_missing: list[dict],
        home_team: str,
        away_team: str,
    ) -> None:
        """
        Adjust adj_lambda berdasarkan pemain kunci yang absen.

        Pakai embedded stats dari MatchLineup.home_missing/away_missing:
        - goals: kontribusi gol musim ini
        - rating: rata-rata rating Sofascore
        - appearances: jumlah penampilan (proxy menit)

        Karena tidak ada position data di missing dict, impact dibagi:
        - 60% ke λ tim sendiri (offensive absence)
        - 40% ke λ lawan (defensive absence / overall team strength)

        Importance = f(goals, rating, appearances)
        - Attacker proxy: goals tinggi → lebih banyak ke own λ
        - Defender proxy: goals rendah, appearances banyak → lebih ke opp λ

        Caps:
        - Single player max impact: 8% λ
        - Total per tim max: 18% λ
        - Hanya aktif jika adj_lambda sudah ada di stats
        """
        from backend.core.prediction.absence_ownership import (
            LEGACY_OWNER,
            LEGACY_TEAM_HARD_CAP,
            assert_owner_policy_cap,
            legacy_absence_effect,
        )

        def _calc_team_impact(missing_list: list[dict]) -> tuple[float, float, list[str]]:
            """
            Return (own_factor, opp_factor, log_lines).
            own_factor < 0 = kurangi λ sendiri
            opp_factor > 0 = naikkan λ lawan
            """
            own_total = 0.0
            opp_total = 0.0
            logs = []
            contributions: list[tuple[dict, object]] = []
            for p in missing_list:
                # Backward-compatible direct callers without ownership metadata
                # remain legacy-owned. Explicit ownership is authoritative.
                if p.get("lambda_owner") not in (None, "", LEGACY_OWNER):
                    continue
                effect = legacy_absence_effect(p)
                if effect is None:
                    continue
                own_total += effect.own_factor_delta
                opp_total += effect.opponent_factor_delta
                contributions.append((p, effect))
                logs.append(
                    f"{p.get('name','?')} imp={effect.importance:.2f} "
                    f"own={effect.own_factor_delta:+.3f} opp={effect.opponent_factor_delta:+.3f} "
                    f"att={'Y' if effect.attacker_proxy else 'N'}"
                )
            # Cap total ±18%
            raw_own, raw_opp = own_total, opp_total
            own_total = max(-LEGACY_TEAM_HARD_CAP, min(LEGACY_TEAM_HARD_CAP, own_total))
            opp_total = max(-LEGACY_TEAM_HARD_CAP, min(LEGACY_TEAM_HARD_CAP, opp_total))
            own_scale = own_total / raw_own if raw_own else 0.0
            opp_scale = opp_total / raw_opp if raw_opp else 0.0
            for event, effect in contributions:
                event["applied_effect"] = {
                    "effect_type": "LEGACY_EVENT_COMPONENT",
                    "own_factor_delta": round(effect.own_factor_delta * own_scale, 6),
                    "opponent_factor_delta": round(effect.opponent_factor_delta * opp_scale, 6),
                    "importance": effect.importance,
                    "attacker_proxy": effect.attacker_proxy,
                    "owner_policy_cap": LEGACY_TEAM_HARD_CAP,
                }
            return own_total, opp_total, logs

        h_own, h_opp, h_logs = _calc_team_impact(home_missing)
        a_own, a_opp, a_logs = _calc_team_impact(away_missing)

        # home λ: pengaruhi dari home_own (pemain home absen) + away_opp (defense away melemah)
        # away λ: pengaruhi dari away_own (pemain away absen) + home_opp (defense home melemah)
        for stats, own_pen, opp_pen, label, own_events, opp_events, destination in [
            (home_stats, h_own, a_opp, home_team, home_missing, away_missing, "home"),
            (away_stats, a_own, h_opp, away_team, away_missing, home_missing, "away"),
        ]:
            if "adj_lambda" not in stats:
                continue
            raw_delta = own_pen + opp_pen
            final_delta = max(-LEGACY_TEAM_HARD_CAP, min(LEGACY_TEAM_HARD_CAP, raw_delta))
            destination_scale = final_delta / raw_delta if raw_delta else 0.0
            total_factor = 1.0 + final_delta
            assert_owner_policy_cap(
                LEGACY_OWNER, total_factor, configured_cap=LEGACY_TEAM_HARD_CAP,
            )
            for event, component_key in (
                *((event, "own_factor_delta") for event in own_events),
                *((event, "opponent_factor_delta") for event in opp_events),
            ):
                effect = event.get("applied_effect") or {}
                if event.get("lambda_owner") != LEGACY_OWNER or component_key not in effect:
                    continue
                effect.setdefault("lambda_destination_deltas", {})[destination] = round(
                    float(effect[component_key]) * destination_scale, 6,
                )
                effect["final_destination_cap"] = LEGACY_TEAM_HARD_CAP
                event["applied_effect"] = effect
            if abs(total_factor - 1.0) < 0.005:
                continue
            old_lam = stats["adj_lambda"]
            new_lam = round(max(0.3, min(4.5, old_lam * total_factor)), 3)
            stats["adj_lambda"] = new_lam
            logger.info(
                f"       MissingAdj → {label}: λ {old_lam}→{new_lam} "
                f"(factor={total_factor:.3f}, own={own_pen:+.3f} opp={opp_pen:+.3f}"
                + (f", combined_cap=±{LEGACY_TEAM_HARD_CAP:.2f}" if final_delta != raw_delta else "")
                + ")"
            )
        if h_logs or a_logs:
            logger.info(f"       MissingAdj players → home: {h_logs} | away: {a_logs}")

    def _apply_rest_adjustment(
        self,
        home_stats: dict,
        away_stats: dict,
        home_team: str,
        away_team: str,
    ) -> None:
        """
        Adjust adj_lambda berdasarkan rest days (Lago-Peñas & Rey 2011, JSSM).

        Lago-Peñas & Rey 2011 (elite Spanish teams):
          - Rest <3 days: performance drop 10-15% (fatigue)
          - Rest 3-4 days: suboptimal
          - Rest 5-7 days: optimal recovery
          - Rest ≥8 days: possible rhythm loss (minor)

        Rest factor per team (multiplier to λ):
          rest <3     → 0.92  (heavy fatigue penalty)
          rest 3-4    → 0.97  (slight penalty)
          rest 5-7    → 1.00  (baseline)
          rest 8-14   → 0.98  (slight rhythm loss)
          rest >14    → 0.95  (long break / return from injury pattern)
          rest None   → 1.00  (no data, neutral)
        """
        def _rest_factor(rest_days: int | None) -> float:
            # rest_days<=0 = artefak (match "selesai" tanggal sama / duplikat fixture);
            # tim mustahil main <1 hari → treat sbg no-data neutral, jangan hukum λ.
            if rest_days is None or rest_days <= 0:
                return 1.00
            if rest_days < 3:   return 0.92
            if rest_days < 5:   return 0.97
            if rest_days <= 7:  return 1.00
            if rest_days <= 14: return 0.98
            return 0.95

        h_rest = home_stats.get("rest_days")
        a_rest = away_stats.get("rest_days")
        h_factor = _rest_factor(h_rest)
        a_factor = _rest_factor(a_rest)

        # Apply absolute per-team factor
        for stats, factor, team_label, rest_days in [
            (home_stats, h_factor, home_team, h_rest),
            (away_stats, a_factor, away_team, a_rest),
        ]:
            if abs(factor - 1.0) < 0.005:
                continue
            if "adj_lambda" not in stats:
                continue
            old_lam = stats["adj_lambda"]
            new_lam = round(max(0.3, min(4.5, old_lam * factor)), 3)
            stats["adj_lambda"] = new_lam
            logger.info(
                f"       RestAdj → {team_label}: rest={rest_days}d → λ {old_lam}→{new_lam} "
                f"(factor={factor:.2f})"
            )

        # ── Differential-based rest adjustment (analysis_deep Sprint 4 finding) ──
        # Empirical pattern (n=200 matches):
        #   home_rest − away_rest  → BB accuracy
        #   ≤ −3d (home less rested): 67%  (sistem OK)
        #   −1 to −2:                 70%  (best)
        #   ±1 (equal):               60%
        #   +1 to +2:                 30%  (sample kecil tapi konsisten)
        #   ≥ +3 (home more rested):  54%  (sistem over-picks Home)
        # Hipotesis: market sudah price-in home rest advantage, model tidak boleh double-count.
        # Counter-adjustment: ketika home lebih istirahat dari away (diff ≥ +2), reduce λ_home 5%.
        if h_rest is not None and a_rest is not None:
            diff = h_rest - a_rest
            if diff >= 2 and "adj_lambda" in home_stats:
                old_lam = home_stats["adj_lambda"]
                new_lam = round(max(0.3, old_lam * 0.95), 3)
                home_stats["adj_lambda"] = new_lam
                logger.info(
                    f"       RestDiff → {home_team}: home +{diff}d more rested → λ {old_lam}→{new_lam} "
                    f"(×0.95, counter over-picking bias)"
                )

    def _compute_adjusted_lambdas_for_source_context(
        self,
        home_stats: dict,
        away_stats: dict,
        league: str,
        source_arbitration,
        *,
        available_as_of: datetime | None = None,
    ) -> tuple[float | None, float | None]:
        if source_arbitration and source_arbitration.production_selected:
            return None, None
        if available_as_of is None:
            # Preserve the small internal seam used by evaluation harnesses
            # that override the legacy three-argument implementation.
            return self._compute_adjusted_lambdas(
                home_stats, away_stats, league,
            )
        return self._compute_adjusted_lambdas(
            home_stats,
            away_stats,
            league,
            available_as_of=available_as_of,
        )

    def _compute_adjusted_lambdas(
        self,
        home_stats: dict,
        away_stats: dict,
        league: str,
        *,
        available_as_of: datetime | None = None,
    ) -> tuple[float | None, float | None]:
        """
        Hitung λ yang disesuaikan dengan kekuatan pertahanan lawan (Dixon-Coles style).

        Formula:
          λ_home = raw_home_λ × (away_team's xGA_away / league_avg_xGA_away)
          λ_away = raw_away_λ × (home_team's xGA_home / league_avg_xGA_home)

        Jika lawan punya pertahanan lemah (xGA > avg), λ naik.
        Jika lawan punya pertahanan kuat (xGA < avg), λ turun.
        Blended 65% adjusted + 35% raw untuk menghindari overcorrection.

        Returns (adj_lambda_home, adj_lambda_away) atau (None, None) jika data kurang.
        """
        # xGA lawan: home team concedes from away teams, away team concedes from home teams
        h_xga_home = home_stats.get("xga_home_pm")   # gol yang diterima home team saat main di kandang
        a_xga_away = away_stats.get("xga_away_pm")   # gol yang diterima away team saat main di tandang

        if h_xga_home is None or a_xga_away is None:
            return None, None

        # League averages — butuh minimal 4 tim dengan data venue split
        _season = self._resolve_season(league)
        _lr_q = self.db.query(TeamStats).filter(
            TeamStats.league == league,
            TeamStats.xga_home_pm.isnot(None),
            TeamStats.xga_away_pm.isnot(None),
        )
        if _season is not None:
            _lr_q = _lr_q.filter(TeamStats.season == _season)
        if available_as_of is not None:
            _lr_q = _lr_q.filter(
                TeamStats.updated_at.isnot(None),
                TeamStats.updated_at <= available_as_of,
            )
        league_rows = _lr_q.all()
        if len(league_rows) < 4:
            return None, None

        lg_avg_xga_home = sum(r.xga_home_pm for r in league_rows) / len(league_rows)
        lg_avg_xga_away = sum(r.xga_away_pm for r in league_rows) / len(league_rows)

        if lg_avg_xga_home <= 0 or lg_avg_xga_away <= 0:
            return None, None

        _ou_reference = {"home": lg_avg_xga_home, "away": lg_avg_xga_away,
                         "teams": len(league_rows), "league": league,
                         "available_as_of": available_as_of.isoformat() if available_as_of else None}
        home_stats["_ou_opponent_reference"] = dict(_ou_reference)
        away_stats["_ou_opponent_reference"] = dict(_ou_reference)

        from backend.core.ou_upstream import opponent_adjusted_lambdas
        return opponent_adjusted_lambdas(home_stats, away_stats, _ou_reference)

    def _compute_league_ha_ratio(
        self,
        league: str,
        *,
        season: str | None = None,
        cutoff_at: datetime | None = None,
        available_as_of: datetime | None = None,
    ) -> float | None:
        """Compute actual home_goals / away_goals ratio dari finished matches musim ini."""
        cache_key = (league, season, cutoff_at, available_as_of)
        if cache_key in self._ha_ratio_cache:
            return self._ha_ratio_cache[cache_key]

        query = self.db.query(Match.home_score, Match.away_score).filter(
            Match.league == league,
            Match.status == "finished",
            Match.home_score.isnot(None),
            Match.away_score.isnot(None),
        )
        if season is not None:
            query = query.filter(Match.season == season)
        if cutoff_at is not None:
            query = query.filter(Match.match_date < cutoff_at)
        if available_as_of is not None:
            query = query.filter(
                Match.updated_at.isnot(None),
                Match.updated_at <= available_as_of,
            )
        matches = query.all()
        if len(matches) < 30:
            self._ha_ratio_cache[cache_key] = None
            return None

        sum_home = sum(m.home_score for m in matches)
        sum_away = sum(m.away_score for m in matches)
        ratio = round(sum_home / sum_away, 3) if sum_away > 0 else None
        self._ha_ratio_cache[cache_key] = ratio
        return ratio

    def _compute_league_xg_efficiency(
        self,
        league: str,
        *,
        available_as_of: datetime | None = None,
    ) -> float | None:
        """Compute league-wide goals/xG ratio. PL = 0.911, Bundesliga = 0.994."""
        cache_key = (league, available_as_of)
        if cache_key in self._xg_eff_cache:
            return self._xg_eff_cache[cache_key]

        _season = self._resolve_season(league)
        _eff_q = self.db.query(TeamStats.avg_goals_for, TeamStats.xg_per_match).filter(
            TeamStats.league == league,
            TeamStats.xg_per_match.isnot(None), TeamStats.xg_per_match > 0,
            TeamStats.avg_goals_for.isnot(None))
        if _season is not None:
            _eff_q = _eff_q.filter(TeamStats.season == _season)
        if available_as_of is not None:
            _eff_q = _eff_q.filter(
                TeamStats.updated_at.isnot(None),
                TeamStats.updated_at <= available_as_of,
            )
        rows = _eff_q.all()
        if len(rows) < 8:
            self._xg_eff_cache[cache_key] = None
            return None

        total_goals = sum(r.avg_goals_for for r in rows)
        total_xg = sum(r.xg_per_match for r in rows)
        eff = round(total_goals / total_xg, 3) if total_xg > 0 else None

        # Only meaningful if > 3% deviation
        if eff is not None and abs(eff - 1.0) <= 0.03:
            eff = None

        self._xg_eff_cache[cache_key] = eff
        return eff

    def _blend_euro_stats(
        self,
        d: dict,
        team_name: str,
        match_league: str,
        *,
        available_as_of: datetime | None = None,
    ) -> dict:
        """
        Jika match adalah kompetisi UEFA/continental dan stats diambil dari liga domestik,
        blend field numerik penting dengan stats European competition (jika ada).
        Weighted by matches_played: domestic bobot lebih besar karena sample lebih banyak.
        Fields yang di-blend: avg_goals_for, avg_goals_against, avg_goals_for/against L5,
        xg_per_match, xga_per_match (jika tersedia di euro stats).
        """
        if match_league not in _CUP_LEAGUES:
            return d
        stats_source = d.get("stats_source", "")
        if stats_source == match_league:
            return d  # stats sudah dari kompetisi yang sama, tidak perlu blend

        # Cari European competition stats untuk tim ini
        euro_stats = self._query_team_stats(
            team_name, match_league, available_as_of=available_as_of,
        )
        if not euro_stats or not euro_stats.matches_played:
            return d

        n_dom  = d.get("matches_played") or 1
        n_euro = euro_stats.matches_played or 1
        total  = n_dom + n_euro

        def _blend(dom_val, euro_val):
            if dom_val is None and euro_val is None:
                return None
            dv = dom_val if dom_val is not None else euro_val
            ev = euro_val if euro_val is not None else dom_val
            return round((dv * n_dom + ev * n_euro) / total, 3)

        blended_fields = {
            "avg_goals_for":      (d.get("avg_goals_for"),      euro_stats.avg_goals_for),
            "avg_goals_against":  (d.get("avg_goals_against"),  euro_stats.avg_goals_against),
            # Sisi euro dibaca langsung dari ORM → guard sentinel 0.0 juga di sini
            # (baris domestik sudah disanitasi di _get_enriched_stats).
            "xg_per_match":       (d.get("xg_per_match"),       _xg_or_none(euro_stats.xg_per_match)),
            "xga_per_match":      (d.get("xga_per_match"),      _xg_or_none(euro_stats.xga_per_match)),
            "goals_for_last5":    (d.get("goals_for_last5"),    euro_stats.goals_for_last5),
            "goals_against_last5":(d.get("goals_against_last5"),euro_stats.goals_against_last5),
        }

        blended = {k: _blend(dv, ev) for k, (dv, ev) in blended_fields.items()}
        changed = {k: v for k, v in blended.items() if v is not None and v != d.get(k)}
        if changed:
            logger.info(
                f"       EuroBlend {team_name} [{stats_source}+{match_league}] "
                f"({n_dom}+{n_euro}mp): " +
                ", ".join(f"{k}={d.get(k,'?')}→{v}" for k, v in changed.items())
            )
            d.update(blended)
        return d

    def _find_domestic_league_stats(
        self,
        team_name: str,
        canonical_team_id: int | None = None,
        *,
        available_as_of: datetime | None = None,
    ) -> "TeamStats | None":
        """
        Cari row TeamStats dengan matches_played terbanyak dari liga domestik (bukan cup/UEFA).
        Dipakai sebagai fallback ketika stats kompetisi spesifik kurang dari threshold.
        """
        from sqlalchemy import or_
        rows = (
            self.db.query(TeamStats)
            .filter(or_(TeamStats.season.is_(None), TeamStats.season.notin_(_SENTINEL_SEASONS)))
        )
        if available_as_of is not None:
            rows = rows.filter(
                TeamStats.updated_at.isnot(None),
                TeamStats.updated_at <= available_as_of,
            )
        rows = rows.all()
        domestic = [r for r in rows if r.league not in _CUP_LEAGUES]
        if canonical_team_id:
            resolved = []
            for league in {r.league for r in domestic}:
                row = resolve_team_stats_row(
                    self.db,
                    team_name,
                    league,
                    canonical_team_id=canonical_team_id,
                    preferred_season=self._resolve_season(league),
                    excluded_seasons=_SENTINEL_SEASONS,
                    as_of=available_as_of,
                )
                if row:
                    resolved.append(row)
            domestic = resolved
        else:
            domestic = [r for r in domestic if r.team_name == team_name]
        if not domestic:
            return None
        # Prefer baris musim yang di-resolve (hindari ambil musim lalu yang
        # matches_played-nya lebih banyak); fallback ke semua kalau kosong.
        seasoned = [r for r in domestic if r.season == self._resolve_season(r.league)]
        pool = seasoned or domestic
        return max(pool, key=self._domestic_row_rank)

    def _cup_stats_cutover_side(
        self,
        team_name: str,
        match_league: str,
        canonical_team_id: int | None,
        context_side,
        resolved_stats: dict,
        *,
        available_as_of: datetime | None = None,
    ) -> dict:
        direct = self._query_team_stats(
            team_name, match_league, canonical_team_id,
            available_as_of=available_as_of,
        )
        domestic = self._find_domestic_league_stats(
            team_name, canonical_team_id,
            available_as_of=available_as_of,
        )
        legacy = direct
        if domestic and (direct is None or (domestic.matches_played or 0) > (direct.matches_played or 0)):
            legacy = domestic
        legacy_source = legacy.league if legacy else match_league
        new_source = context_side.parent_competition_key or resolved_stats.get("stats_source") or match_league
        return {
            "legacy_source": legacy_source,
            "legacy_team_stats_row_id": int(legacy.id) if legacy else None,
            "resolved_source": new_source,
            "resolved_team_stats_row_id": context_side.team_stats_row_id,
            "resolved_season": context_side.evidence_season,
            "source_changed": bool(new_source and new_source != legacy_source),
        }

    @staticmethod
    def _domestic_row_rank(row) -> tuple:
        """Peringkat baris domestik — makin besar makin dipilih.

        Dulu peringkatnya HANYA `matches_played`. Itu benar selama `seasoned`
        terisi, tapi saat musim berjalan BELUM punya baris (jendela rollover,
        mis. awal Agustus untuk liga Eropa) `seasoned` kosong dan tie-break
        berubah diam-diam jadi "paling banyak main SEPANJANG SEJARAH" — yang
        sistematis memilih musim lama dan divisi lama. Terukur 2026-08-02:
          • Lazio  → Serie A 24/25 (mp 38, xg 0.0 sentinel) MENGALAHKAN
                     Serie A 25/26 (mp 35, xg 1.22 RIIL)
          • Burnley→ Championship 24/25 (mp 46, xg 0.0) MENGALAHKAN
                     Premier League 25/26 (mp 35, xg 0.97) — prediksi cup tim
                     Premier League memakai gol divisi bawah musim lalu.
        Selama proxy goals→xG masih ada, cacat ini tak terlihat: λ tetap terisi
        dari `avg_goals_for` sehingga angkanya "masuk akal". Setelah proxy itu
        dihapus (commit 75c1ced, "never fabricate xG from goals"), baris basi
        ber-sentinel menghasilkan λ default 1.3 FLAT — jadi cacatnya muncul ke
        permukaan, persis seperti yang dimaksud penghapusan proxy tersebut.

        Urutan kunci, dan alasan tiap tingkat:
        1. MATANG (`matches_played` ≥ ambang) — baris tipis musim terbaru tak
           boleh mengalahkan musim penuh sebelumnya. Memakai ambang yang SUDAH
           ada (`_MIN_MATCHES_FOR_COMPETITION_STATS`), bukan knob baru.
        2. MUSIM TERBARU — menyelaraskan dengan konvensi yang sudah dipakai
           `team_identity_service.resolve_team_stats_row` (`sorted(season,
           reverse=True)`); `_find_domestic_league_stats` selama ini satu-satunya
           yang menyimpang.
        3. PUNYA xG RIIL — tie-break antar baris SEMUSIM (bisa terjadi saat satu
           tim punya baris di dua liga di musim yang sama, mis. artefak
           split-brain rollover). Sengaja DI BAWAH recency: memilih xG berumur
           2-3 musim di atas data musim lalu menukar satu bias dengan bias lain
           yang lebih buruk (rotasi skuad, promosi/degradasi).
        4. `matches_played` — tie-break terakhir, maksud aslinya dipertahankan.

        Konsekuensi jujur: bila baris musim TERBARU memang tak ber-xG sementara
        baris lebih lama punya, peringkat ini tetap memilih yang terbaru → λ
        default 1.3. Itu coverage gap yang harus ditutup di sisi DATA (scrape),
        bukan disamarkan lagi dengan proxy gol.
        """
        mp = row.matches_played or 0
        return (
            1 if mp >= _MIN_MATCHES_FOR_COMPETITION_STATS else 0,
            _season_start_year(row.season),
            1 if _row_has_real_xg(row) else 0,
            mp,
        )

    def _join_lineup_player_stats_id_first(
        self,
        starting: list,
        missing: list,
        team_name: str,
        match_id: int,
        side: str,
        nonstarting_role: str = "missing",
        *,
        as_of: datetime | None = None,
    ) -> "tuple[list[dict] | None, dict]":
        """ID-first join: fotmob_player_id → PlayerStats.

        Priority:
        1. FotmobMatchLineupPlayer (has fotmob_player_id) → join PlayerStats by fotmob_player_id
        2. Fallback: name-based join from MatchLineup data (existing logic)

        Returns (player_list, join_report) where join_report tracks mode stats for snapshot.
        """
        from backend.models.database import FotMobMatchLineupPlayer
        report: dict = {"joined_by_id": 0, "joined_by_name_fallback": 0, "missing_count": 0, "missing": []}

        # Try to get FotmobMatchLineupPlayer rows (graph table with real IDs)
        lineup_query = self.db.query(FotMobMatchLineupPlayer).filter(
            FotMobMatchLineupPlayer.match_id == str(match_id),
            FotMobMatchLineupPlayer.side == side,
        )
        if as_of is not None:
            lineup_query = lineup_query.filter(
                FotMobMatchLineupPlayer.scraped_at.isnot(None),
                FotMobMatchLineupPlayer.scraped_at <= as_of,
                FotMobMatchLineupPlayer.updated_at.isnot(None),
                FotMobMatchLineupPlayer.updated_at <= as_of,
            )
        fotmob_lp_rows = lineup_query.all()

        if fotmob_lp_rows:
            from backend.core.prediction.absence_ownership import normalize_person_name

            def _entry_id(item: dict) -> str | None:
                value = item.get("player_id") or item.get("fotmob_player_id")
                return str(value).strip() if value not in (None, "") else None

            def _target_maps(items: list) -> tuple[dict[str, dict], dict[str, dict]]:
                by_id: dict[str, dict] = {}
                by_name: dict[str, dict] = {}
                for item in items or []:
                    if not isinstance(item, dict):
                        continue
                    pid = _entry_id(item)
                    if pid:
                        by_id[pid] = item
                    name_key = normalize_person_name(item.get("name") or item.get("player_name"))
                    if name_key:
                        by_name[name_key] = item
                return by_id, by_name

            start_by_id, start_by_name = _target_maps(starting)
            other_by_id, other_by_name = _target_maps(missing)

            # Build lookup from fotmob_player_id → PlayerStats (source=fotmob)
            player_ids = [r.fotmob_player_id for r in fotmob_lp_rows if r.fotmob_player_id]
            ps_by_id: dict[str, "PlayerStats"] = {}
            if player_ids:
                player_stats_query = self.db.query(PlayerStats).filter(
                    PlayerStats.source == "fotmob",
                    PlayerStats.fotmob_player_id.in_(player_ids),
                )
                if as_of is not None:
                    player_stats_query = player_stats_query.filter(
                        PlayerStats.scraped_at.isnot(None),
                        PlayerStats.scraped_at <= as_of,
                    )
                ps_rows = player_stats_query.all()
                ps_by_id = {r.fotmob_player_id: r for r in ps_rows}

            out = []
            for lp in fotmob_lp_rows:
                role = str(lp.lineup_role or "").lower()
                is_start = role == "starter"
                if role not in ("starter", nonstarting_role):
                    continue
                lp_id = str(lp.fotmob_player_id).strip() if lp.fotmob_player_id else None
                lp_name = normalize_person_name(lp.player_name)
                target = (
                    (start_by_id.get(lp_id) if lp_id else None) or start_by_name.get(lp_name)
                    if is_start else
                    (other_by_id.get(lp_id) if lp_id else None) or other_by_name.get(lp_name)
                )
                # Crucial ownership boundary: do not turn every substitute or
                # unrelated graph row into a missing player merely because a
                # starter list is present.
                if target is None:
                    continue

                ps = ps_by_id.get(lp.fotmob_player_id)
                if ps:
                    d = {c.name: getattr(ps, c.name) for c in PlayerStats.__table__.columns}
                    d["is_starting"] = is_start
                    d["lineup_role"] = role
                    if role == "missing":
                        d["absence_id"] = target.get("absence_id")
                        d["absence_source"] = target.get("source")
                    out.append(d)
                    report["joined_by_id"] += 1
                else:
                    # ID known but no PlayerStats → try name fallback for this player
                    nm_result = self._join_single_player_by_name(
                        lp.player_name, team_name, as_of=as_of,
                    )
                    if nm_result:
                        nm_result["is_starting"] = is_start
                        nm_result["lineup_role"] = role
                        if role == "missing":
                            nm_result["absence_id"] = target.get("absence_id")
                            nm_result["absence_source"] = target.get("source")
                        out.append(nm_result)
                        report["joined_by_name_fallback"] += 1
                    else:
                        report["missing_count"] += 1
                        report["missing"].append({
                            "name": lp.player_name,
                            "fotmob_player_id": lp.fotmob_player_id,
                        })
            if out:
                logger.info(
                    f"       [PlayerJoin/id-first] {team_name} {side}: "
                    f"{report['joined_by_id']} by-id, "
                    f"{report['joined_by_name_fallback']} name-fallback, "
                    f"{report['missing_count']} missing"
                )
                return out, report
            # No matches from graph table → fall through to name-only

        # Fallback: name-based join (original logic, but tagged)
        result = self._join_lineup_player_stats(
            starting, missing, team_name, as_of=as_of,
        )
        if result and nonstarting_role != "missing":
            for player in result:
                if not player.get("is_starting"):
                    player["lineup_role"] = nonstarting_role
                    player.pop("absence_id", None)
                    player.pop("absence_source", None)
        if result:
            n = len(result)
            report["joined_by_name_fallback"] = n
            report["missing_count"] = max(0, len(starting) + len(missing) - n)
            logger.info(f"       [PlayerJoin/name-fallback] {team_name} {side}: {n} matched")
        return result, report

    def _ensure_fotmob_cache(self, *, as_of: datetime | None = None):
        """Cache PlayerStats(fotmob) sekali per predict: list (row, norm_name) +
        inverted index token→kandidat (prune fuzzy global dari ~20k → puluhan)."""
        if (
            getattr(self, "_fotmob_cand", None) is not None
            and getattr(self, "_fotmob_cache_as_of", None) == as_of
        ):
            return
        _norm = lambda s: (s or "").lower().strip()
        query = self.db.query(PlayerStats).filter(PlayerStats.source == "fotmob")
        if as_of is not None:
            query = query.filter(
                PlayerStats.scraped_at.isnot(None),
                PlayerStats.scraped_at <= as_of,
            )
        rows = query.all()
        self._fotmob_cand = [(r, _norm(r.player_name)) for r in rows]
        self._fotmob_cache_as_of = as_of
        idx: dict = {}
        for r, rn in self._fotmob_cand:
            for tok in set(rn.split()):
                if len(tok) >= 3:
                    idx.setdefault(tok, []).append((r, rn))
        self._fotmob_token_idx = idx

    def _fotmob_token_pool(self, nn: str) -> list:
        """Kandidat global yg berbagi ≥1 token (≥3 char) dgn nn. Pemain yg genuine
        tak ada di PlayerStats → pool kecil/kosong → fuzzy global tak lagi O(20k)."""
        idx = getattr(self, "_fotmob_token_idx", None) or {}
        seen, pool = set(), []
        for tok in set(nn.split()):
            if len(tok) >= 3:
                for r, rn in idx.get(tok, ()):
                    if id(r) not in seen:
                        seen.add(id(r))
                        pool.append((r, rn))
        return pool

    def _join_single_player_by_name(
        self,
        name: str,
        team_name: str,
        *,
        as_of: datetime | None = None,
    ) -> "dict | None":
        """Single-player name-based lookup (fallback dalam id-first join).

        PERF: pakai cache `_fotmob_cand` (sama dgn _join_lineup_player_stats) +
        team-pool-first + substring-floor/ratio-cutoff. Dulu query SELURUH tabel
        PlayerStats(fotmob) + SequenceMatcher penuh TIAP pemain (id-first 0-by-id
        → ~2s/pemain × 23 = 45s/tim, predict "stuck"; MLS 23221).
        """
        from difflib import SequenceMatcher
        if not name:
            return None
        _norm = lambda s: (s or "").lower().strip()
        nn, tn = _norm(name), _norm(team_name)
        self._ensure_fotmob_cache(as_of=as_of)
        cand = self._fotmob_cand
        if not cand:
            return None

        def _team_aligned(rt):
            r = _norm(rt)
            return bool(r and tn and (r == tn or tn in r or r in tn))

        _ln = len(nn)
        def _best(pool, team_bonus):
            bn, br = None, 0.0
            for r, rn in pool:
                if nn and (nn in rn or rn in nn):
                    sc = 0.9
                else:
                    # length pre-filter: ratio>=0.86 mustahil bila max/min panjang
                    # >1.35 (ratio<=2·min/(min+max)) → skip SequenceMatcher mahal.
                    _l = len(rn)
                    _hi, _lo = (_l, _ln) if _l >= _ln else (_ln, _l)
                    if _lo == 0 or _hi / _lo > 1.35:
                        continue
                    sc = SequenceMatcher(None, nn, rn).ratio()
                    if sc < 0.6:
                        continue
                if team_bonus and sc >= 0.8:
                    sc += 0.05
                if sc > br:
                    bn, br = r, sc
            return bn, br

        aligned = [(r, rn) for (r, rn) in cand if _team_aligned(r.team_name)]
        bn, br = _best(aligned, team_bonus=True)          # pool tim dulu (~25 baris)
        if not (bn and br >= 0.86):
            bn, br = _best(self._fotmob_token_pool(nn), team_bonus=False)  # global PRUNED
        if bn and br >= 0.86:
            return {c.name: getattr(bn, c.name) for c in PlayerStats.__table__.columns}
        return None

    def _join_lineup_player_stats(
        self,
        starting: list,
        missing: list,
        team_name: str,
        *,
        as_of: datetime | None = None,
    ) -> "list[dict] | None":
        """Cocokkan nama pemain lineup → PlayerStats by fuzzy nama (name-global).

        FOTMOB-ONLY (keputusan user 2026-06-14): sumber lama whoscored/sofascore TIDAK
        dipakai lagi. Lineup hanya simpan nama (tanpa player_id) → join by-id mustahil;
        cocokkan nama lineup ke rows source='fotmob', kesamaan tim sbg tiebreaker.
        Return list dict kolom PlayerStats + is_starting, atau None.
        """
        from difflib import SequenceMatcher
        names = [(p.get("name"), True, p) for p in (starting or []) if p.get("name")] + \
                [(p.get("name"), False, p) for p in (missing or []) if p.get("name")]
        if not names:
            return None

        def _norm(s):
            return (s or "").lower().strip()

        tn = _norm(team_name)

        def _team_aligned(rt):
            r = _norm(rt)
            return bool(r and tn and (r == tn or tn in r or r in tn))

        # Cache baris fotmob + nama ter-normalisasi sekali per service instance
        # (dulu di-query + _norm ulang 20k× per predict → 83% wall-time). Precompute
        # (row, norm_name) sekali; partisi ke pool tim vs global.
        self._ensure_fotmob_cache(as_of=as_of)
        cand = self._fotmob_cand
        if not cand:
            return None
        aligned = [(r, rn) for (r, rn) in cand if _team_aligned(r.team_name)]

        def _best(nn, pool, team_bonus):
            """Best (row, score) untuk nama nn di pool. Substring → floor 0.9 (skip
            difflib); length pre-filter (max/min>1.35 → ratio<0.86 mustahil) +
            ratio<0.6 di-cutoff (tak akan capai 0.86)."""
            bn, br = None, 0.0
            _ln = len(nn)
            for r, rn in pool:
                if nn and (nn in rn or rn in nn):
                    sc = 0.9
                else:
                    _l = len(rn)
                    _hi, _lo = (_l, _ln) if _l >= _ln else (_ln, _l)
                    if _lo == 0 or _hi / _lo > 1.35:
                        continue
                    sc = SequenceMatcher(None, nn, rn).ratio()
                    if sc < 0.6:
                        continue
                if team_bonus and sc >= 0.8:
                    sc += 0.05
                if sc > br:
                    bn, br = r, sc
            return bn, br

        out = []
        for nm, is_start, lineup_entry in names:
            nn = _norm(nm)
            # Pool tim dulu (murah ~25 baris); global hanya bila tim gagal capai ambang.
            bn, br = _best(nn, aligned, team_bonus=True)
            if not (bn and br >= 0.86):
                bn, br = _best(nn, self._fotmob_token_pool(nn), team_bonus=False)
            if bn and br >= 0.86:   # nama match (diakritik/typo lolos; agak ketat krn global)
                d = {c.name: getattr(bn, c.name) for c in PlayerStats.__table__.columns}
                d["is_starting"] = is_start
                d["lineup_role"] = "starter" if is_start else "missing"
                if not is_start:
                    d["absence_id"] = lineup_entry.get("absence_id")
                    d["absence_source"] = lineup_entry.get("source")
                out.append(d)
        if out:
            logger.info(f"       [PlayerJoin] {team_name}: {len(out)}/{len(names)} pemain (fotmob, name-global)")
            return out
        return None

    def _get_enriched_stats(
        self,
        team_name: str,
        league: str,
        canonical_team_id: int | None = None,
        *,
        season: str | None = None,
        cutoff_at: datetime | None = None,
        exclude_match_id: int | None = None,
        parent_competition: str | None = None,
        available_as_of: datetime | None = None,
    ) -> dict:
        # A resolved domestic-cup parent is identity, not a sample-size choice.
        # It therefore enters before the legacy competition lookup and cannot
        # lose a tie against a one-match cup row.
        stats = (
            self._query_team_stats(
                team_name, parent_competition, canonical_team_id,
                available_as_of=available_as_of,
            )
            if parent_competition else self._query_team_stats(
                team_name, league, canonical_team_id,
                available_as_of=available_as_of,
            )
        )
        stats_source = parent_competition or league
        lookup_league = parent_competition or league

        # Name-map + fuzzy fallback — handle ESPN vs Sofascore name mismatch
        # (e.g. "Tromso" di Match vs "Tromsø IL" di TeamStats)
        if not stats:
            # 1. Cek explicit map — None = skip (hindari false fuzzy match)
            if team_name in _ESPN_TO_TS:
                mapped_name = _ESPN_TO_TS[team_name]
                if mapped_name is None:
                    pass  # explicit skip — langsung ke domestic fallback
                else:
                    stats = self._query_team_stats(
                        mapped_name, lookup_league, canonical_team_id,
                        available_as_of=available_as_of,
                    )
                    if stats:
                        logger.info(f"       Stats name map: '{team_name}' → '{mapped_name}' [{lookup_league}]")
            # 2. Fuzzy fallback jika tidak ada di map
            if not stats and team_name not in _ESPN_TO_TS:
                from difflib import SequenceMatcher
                season = self._resolve_season(lookup_league)
                from sqlalchemy import or_ as _or
                _no_sentinel = _or(TeamStats.season.is_(None), TeamStats.season.notin_(_SENTINEL_SEASONS))
                lr_q = self.db.query(TeamStats).filter(TeamStats.league == lookup_league)
                if available_as_of is not None:
                    lr_q = lr_q.filter(
                        TeamStats.updated_at.isnot(None),
                        TeamStats.updated_at <= available_as_of,
                    )
                if season is not None:
                    lr_q = lr_q.filter(TeamStats.season == season)
                else:
                    lr_q = lr_q.filter(_no_sentinel)
                league_rows = lr_q.all()
                if not league_rows:
                    fallback_q = self.db.query(TeamStats).filter(
                        TeamStats.league == lookup_league, _no_sentinel,
                    )
                    if available_as_of is not None:
                        fallback_q = fallback_q.filter(
                            TeamStats.updated_at.isnot(None),
                            TeamStats.updated_at <= available_as_of,
                        )
                    league_rows = fallback_q.all()
                if league_rows:
                    # Audit #4: threshold 0.75 tanpa margin bisa salah tim —
                    # ratio("manchester united","manchester city") ≈ 0.81 → stats
                    # tim SALAH terpakai diam-diam. Kini: threshold 0.85 (suffix
                    # sama bisa dorong pasangan salah-tim ke ~0.84) + wajib
                    # margin ≥0.05 vs runner-up (nama tim BERBEDA — multi-baris
                    # musim tim yang sama tidak boleh memalsukan margin).
                    # Typo/diakritik legit tetap lolos (≈0.89-0.97); yang ambigu
                    # kini GAGAL KERAS dengan instruksi tambah _ESPN_TO_TS.
                    best_row, best_score, second_score = None, 0.0, 0.0
                    for row in league_rows:
                        score = SequenceMatcher(None, team_name.lower(), row.team_name.lower()).ratio()
                        if score > best_score:
                            if best_row is not None and row.team_name != best_row.team_name:
                                second_score = best_score
                            best_score, best_row = score, row
                        elif best_row is not None and row.team_name != best_row.team_name and score > second_score:
                            second_score = score
                    _margin = best_score - second_score
                    if best_score >= 0.85 and _margin >= 0.05:
                        logger.warning(
                            f"       Stats FUZZY match: '{team_name}' → '{best_row.team_name}' "
                            f"[{lookup_league}] (score={best_score:.2f}, margin={_margin:.2f}) — "
                            f"verifikasi & tambahkan ke _ESPN_TO_TS bila benar"
                        )
                        stats = best_row
                    elif best_score >= 0.75:
                        logger.warning(
                            f"       Stats fuzzy DITOLAK: '{team_name}' ~ '{best_row.team_name}' "
                            f"(score={best_score:.2f}, margin={_margin:.2f}) — ambigu/terlalu rendah; "
                            f"tambahkan mapping eksplisit di _ESPN_TO_TS"
                        )

        # Fallback ke liga domestik jika:
        # 1. Tidak ada data untuk kompetisi ini, atau
        # 2. Data ada tapi kurang dari threshold (sample terlalu kecil)
        if not stats or (stats.matches_played or 0) < _MIN_MATCHES_FOR_COMPETITION_STATS:
            fallback = None if parent_competition else self._find_domestic_league_stats(
                team_name, canonical_team_id,
                available_as_of=available_as_of,
            )
            if fallback and (not stats or (fallback.matches_played or 0) > (stats.matches_played or 0)):
                logger.info(
                    f"       Stats fallback: {team_name} [{league}] "
                    f"({stats.matches_played if stats else 0} games) → [{fallback.league}] "
                    f"({fallback.matches_played} games)"
                )
                stats = fallback
                stats_source = fallback.league

        if not stats:
            return {"league": league, "stats_source": league}

        d = {
            "league": stats.league,
            "stats_source": stats_source,
            "season": stats.season,
            "matches_played": stats.matches_played,
            "sc_matches_played": stats.matches_played,
            "goals_for": stats.goals_for,
            "goals_against": stats.goals_against,
            "xg": stats.xg,
            "xga": stats.xga,
            "xg_per_match": stats.xg_per_match,
            "xga_per_match": stats.xga_per_match,
            "avg_goals_for": stats.avg_goals_for,
            "avg_goals_against": stats.avg_goals_against,
            "form": stats.form,
            # Last 5 match stats
            "xg_last5":            stats.xg_last5,
            "xga_last5":           stats.xga_last5,
            "goals_for_last5":     stats.goals_for_last5,
            "goals_against_last5": stats.goals_against_last5,
            # Venue split stats (home vs away separate)
            "xg_home_pm":       stats.xg_home_pm,
            "xga_home_pm":      stats.xga_home_pm,
            "gf_home_pm":       stats.gf_home_pm,
            "ga_home_pm":       stats.ga_home_pm,
            "xg_away_pm":       stats.xg_away_pm,
            "xga_away_pm":      stats.xga_away_pm,
            "gf_away_pm":       stats.gf_away_pm,
            "ga_away_pm":       stats.ga_away_pm,
            # Jumlah laga di balik venue split — dipakai `shrink_venue_xg`.
            # NULL = provenance tak diketahui → venue dibiarkan apa adanya.
            "xg_home_matches":  stats.xg_home_matches,
            "xg_away_matches":  stats.xg_away_matches,
            "xg_home_last5":    stats.xg_home_last5,
            "xga_home_last5":   stats.xga_home_last5,
            "xg_away_last5":    stats.xg_away_last5,
            "xga_away_last5":   stats.xga_away_last5,
            # Sofascore basic stats
            "avg_possession":      stats.avg_possession,
            "avg_shots":           stats.avg_shots,
            "avg_shots_on_target": stats.avg_shots_on_target,
            "avg_corners":         stats.avg_corners,
            # Pressing (Understat)
            "ppda": getattr(stats, "ppda", None),
            # Sofascore extended stats
            "big_chances_created_pm": getattr(stats, "big_chances_created_pm", None),
            "big_chances_missed_pm":  getattr(stats, "big_chances_missed_pm",  None),
            "accurate_passes_pct":    getattr(stats, "accurate_passes_pct",    None),
            "key_passes_pm":          getattr(stats, "key_passes_pm",          None),
            "tackles_pm":             getattr(stats, "tackles_pm",             None),
            "interceptions_pm":       getattr(stats, "interceptions_pm",       None),
            "clearances_pm":          getattr(stats, "clearances_pm",          None),
            "fouls_pm":               getattr(stats, "fouls_pm",               None),
            "clean_sheets":           getattr(stats, "clean_sheets",           None),
            "clean_sheet_pct":        getattr(stats, "clean_sheet_pct",        None),
            "dribbles_pm":            getattr(stats, "dribbles_pm",            None),
            "sc_xg_per_match":        getattr(stats, "sc_xg_per_match",        None),
            "sc_xga_per_match":       getattr(stats, "sc_xga_per_match",       None),
            # WhoScored team-level model xG/xGA (sumber terpisah, untuk gate _has_xga di NT/WC)
            "ws_xg_per_match":        getattr(stats, "ws_xg_per_match",        None),
            "ws_xga_per_match":       getattr(stats, "ws_xga_per_match",       None),
            "ws_xg_apps":             getattr(stats, "ws_xg_apps",             None),
            "ws_xg_competition":      getattr(stats, "ws_xg_competition",      None),
            "ws_xg_home_pm":          getattr(stats, "ws_xg_home_pm",          None),
            "ws_xga_home_pm":         getattr(stats, "ws_xga_home_pm",         None),
            "ws_xg_away_pm":          getattr(stats, "ws_xg_away_pm",          None),
            "ws_xga_away_pm":         getattr(stats, "ws_xga_away_pm",         None),
            # Sampel per-venue: dipakai menyaring split venue di jalur legacy
            # (dulu ditulis tapi tak pernah dibaca).
            "ws_xg_home_apps":        getattr(stats, "ws_xg_home_apps",        None),
            "ws_xg_away_apps":        getattr(stats, "ws_xg_away_apps",        None),
            # Bug fix — var_goals (kritikal untuk NegBinomial)
            "var_goals_home":         getattr(stats, "var_goals_home",         None),
            "var_goals_away":         getattr(stats, "var_goals_away",         None),
            "var_goals_overall":      getattr(stats, "var_goals_overall",      None),
            # Ukuran sampel varians venue — dipakai `shrink_nb_variance`.
            "var_goals_home_matches": getattr(stats, "var_goals_home_matches", None),
            "var_goals_away_matches": getattr(stats, "var_goals_away_matches", None),
            # Kartu (disiplin)
            "avg_yellow_cards":       getattr(stats, "avg_yellow_cards",       None),
            "avg_red_cards":          getattr(stats, "avg_red_cards",          None),
            # sc_* extended stats
            "sc_avg_rating":              getattr(stats, "sc_avg_rating",              None),
            "sc_assists_pm":              getattr(stats, "sc_assists_pm",              None),
            "sc_big_chances_pm":          getattr(stats, "sc_big_chances_pm",          None),
            "sc_shots_off_target_pm":     getattr(stats, "sc_shots_off_target_pm",     None),
            "sc_blocked_shots_pm":        getattr(stats, "sc_blocked_shots_pm",        None),
            "sc_hit_woodwork":            getattr(stats, "sc_hit_woodwork",            None),
            "sc_fast_breaks":             getattr(stats, "sc_fast_breaks",             None),
            "sc_fast_break_goals":        getattr(stats, "sc_fast_break_goals",        None),
            "sc_penalty_goals":           getattr(stats, "sc_penalty_goals",           None),
            "sc_penalties_taken":         getattr(stats, "sc_penalties_taken",         None),
            "sc_free_kick_goals":         getattr(stats, "sc_free_kick_goals",         None),
            "sc_free_kick_shots":         getattr(stats, "sc_free_kick_shots",         None),
            "sc_free_kicks_pm":           getattr(stats, "sc_free_kicks_pm",           None),
            "sc_goals_inside_box":        getattr(stats, "sc_goals_inside_box",        None),
            "sc_shots_inside_box":        getattr(stats, "sc_shots_inside_box",        None),
            "sc_goals_outside_box":       getattr(stats, "sc_goals_outside_box",       None),
            "sc_shots_outside_box":       getattr(stats, "sc_shots_outside_box",       None),
            "sc_left_foot_goals":         getattr(stats, "sc_left_foot_goals",         None),
            "sc_right_foot_goals":        getattr(stats, "sc_right_foot_goals",        None),
            "sc_headed_goals":            getattr(stats, "sc_headed_goals",            None),
            "sc_own_half_passes_pm":      getattr(stats, "sc_own_half_passes_pm",      None),
            "sc_own_half_passes_pct":     getattr(stats, "sc_own_half_passes_pct",     None),
            "sc_opp_half_passes_pm":      getattr(stats, "sc_opp_half_passes_pm",      None),
            "sc_opp_half_passes_pct":     getattr(stats, "sc_opp_half_passes_pct",     None),
            "sc_long_balls_pm":           getattr(stats, "sc_long_balls_pm",           None),
            "sc_long_balls_pct":          getattr(stats, "sc_long_balls_pct",          None),
            "sc_crosses_pm":              getattr(stats, "sc_crosses_pm",              None),
            "sc_crosses_pct":             getattr(stats, "sc_crosses_pct",             None),
            "sc_saves_pm":                getattr(stats, "sc_saves_pm",                None),
            "sc_ball_recovery_pm":        getattr(stats, "sc_ball_recovery_pm",        None),
            "sc_errors_leading_to_shot":  getattr(stats, "sc_errors_leading_to_shot",  None),
            "sc_errors_leading_to_goal":  getattr(stats, "sc_errors_leading_to_goal",  None),
            "sc_penalties_committed":     getattr(stats, "sc_penalties_committed",     None),
            "sc_penalty_goals_conceded":  getattr(stats, "sc_penalty_goals_conceded",  None),
            "sc_clearances_off_line":     getattr(stats, "sc_clearances_off_line",     None),
            "sc_last_man_tackles":        getattr(stats, "sc_last_man_tackles",        None),
            "sc_duels_won_pm":            getattr(stats, "sc_duels_won_pm",            None),
            "sc_duels_won_pct":           getattr(stats, "sc_duels_won_pct",           None),
            "sc_ground_duels_won_pct":    getattr(stats, "sc_ground_duels_won_pct",    None),
            "sc_aerial_duels_won_pm":     getattr(stats, "sc_aerial_duels_won_pm",     None),
            "sc_aerial_duels_won_pct":    getattr(stats, "sc_aerial_duels_won_pct",    None),
            "sc_possession_lost_pm":      getattr(stats, "sc_possession_lost_pm",      None),
            "sc_offsides_pm":             getattr(stats, "sc_offsides_pm",             None),
        }

        # Normalisasi sentinel 0.0 → None SEBELUM euro blend & fallback chain:
        # dengan ini _blend_euro_stats tidak merata-ratakan sentinel dengan nilai
        # riil, dan fallback ms-xG / goals-proxy (yang cek `is None`) aktif
        # sebagaimana didesain alih-alih λ jatuh ke default 1.3.
        _dropped_xg = _drop_zero_xg_sentinels(d)
        if _dropped_xg:
            logger.info(
                f"       [ZeroSentinel] {team_name} [{stats.league}]: "
                f"xG sentinel 0.0 di-drop → None: {', '.join(_dropped_xg)}"
            )

        # Legacy NT imports stored average goals in the generic xG columns.
        # Keep that representation out of the xG chain so SofaScore/event xG,
        # match-level xG, or the completed-prior estimate can take precedence.
        _generic_xg = _xg_or_none(d.get("xg_per_match"))
        _generic_xga = _xg_or_none(d.get("xga_per_match"))
        _gf = _xg_or_none(d.get("avg_goals_for"))
        _ga = _xg_or_none(d.get("avg_goals_against"))
        if _generic_xg is not None and _generic_xga is not None and _gf is not None and _ga is not None and \
                abs(_generic_xg - _gf) < 0.0001 and abs(_generic_xga - _ga) < 0.0001:
            for _key in ("xg_per_match", "xga_per_match", "xg_home_pm", "xga_home_pm", "xg_away_pm", "xga_away_pm"):
                d[_key] = None
            logger.info("       [XG-Provenance] generic goals proxy removed for %s", team_name)

        # Tier-A current-season xG is authoritative from WhoScored. Source
        # arbitration is still in legacy mode on this prediction path, so apply
        # the Tier-A provider priority here before the legacy per-metric
        # Sofascore promotion below. Require a complete, competition-matched
        # pair from the requested season; never relabel a prior-season row as
        # current-season WhoScored evidence.
        _requested_stats_season = season or self._resolve_season(league)
        _ws_xg = _xg_or_none(d.get("ws_xg_per_match"))
        _ws_xga = _xg_or_none(d.get("ws_xga_per_match"))
        _ws_apps = int(d.get("ws_xg_apps") or 0)
        _ws_competition = str(d.get("ws_xg_competition") or "").strip()
        _ws_xg_home = _xg_or_none(d.get("ws_xg_home_pm"))
        _ws_xg_away = _xg_or_none(d.get("ws_xg_away_pm"))
        _ws_xga_home = _xg_or_none(d.get("ws_xga_home_pm"))
        _ws_xga_away = _xg_or_none(d.get("ws_xga_away_pm"))
        # Split venue WhoScored hanya diterbitkan bila sampel per-venue cukup.
        # `ws_xg_home_apps`/`ws_xg_away_apps` selama ini DITULIS tapi tak pernah
        # dibaca, sehingga rata-rata 1-2 laga venue bisa lolos ke λ lewat gerbang
        # overall `ws_xg_apps >= 2`. Ambangnya memakai dial yang sama dengan jalur
        # tulis kolom (`VENUE_XG_MIN_MATCHES`); venue yang ditahan tidak dibuang —
        # `resolve_whoscored_lambda_pair` memakai baseline overall untuknya.
        _ws_venue_min = _MIN_CURRENT_XG_MATCHES_FOR_RATE
        (
            _ws_xg_home, _ws_xg_away, _ws_xga_home, _ws_xga_away,
        ), _ws_venue_dropped = gate_whoscored_venue_by_sample(
            _ws_xg_home, _ws_xg_away, _ws_xga_home, _ws_xga_away,
            d.get("ws_xg_home_apps"), d.get("ws_xg_away_apps"),
            _ws_venue_min,
        )
        _use_current_tier_a_whoscored = (
            stats.league in TIER_A_LEAGUES
            and stats.league == league
            and _requested_stats_season is not None
            and str(d.get("season") or "") == str(_requested_stats_season)
            and _ws_competition == stats.league
            and _ws_apps >= 2
            and _ws_xg is not None
            and _ws_xga is not None
        )
        if _use_current_tier_a_whoscored:
            # Select the provider as a pair so xG and xGA cannot come from
            # different sources merely because one generic field was empty.
            d["xg_per_match"] = _ws_xg
            d["xga_per_match"] = _ws_xga
            # WhoScored kini membawa split venue (scope Home/Away). Pakai split
            # riil bila ada; baseline netral hanya fallback bila split tak
            # tersedia — supaya per-metric prior fallback tidak memasukkan
            # home/away musim lalu ke rantai λ.
            d["xg_home_pm"], d["xg_away_pm"], d["xga_home_pm"], d["xga_away_pm"] = (
                resolve_whoscored_lambda_pair(
                    _ws_xg, _ws_xga, _ws_xg_home, _ws_xg_away, _ws_xga_home, _ws_xga_away,
                )
            )
            d["xg_home_matches"] = d["xg_away_matches"] = None
            d["native_xg_provider"] = "whoscored"
            logger.info(
                "       [XGSource] %s [%s %s] WhoScored pair selected "
                "(xG=%.3f xGA=%.3f n=%s)",
                team_name, stats.league, d.get("season"), _ws_xg, _ws_xga, _ws_apps,
            )
            if _ws_venue_dropped:
                logger.info(
                    "       [XGSource] %s [%s %s] venue WhoScored DITAHAN (%s): "
                    "sampel venue < %d laga → λ pakai baseline overall",
                    team_name, stats.league, d.get("season"),
                    ",".join(_ws_venue_dropped), _ws_venue_min,
                )

        # Sofascore aggregates remain a fallback for other tiers and when a
        # valid current-season Tier-A WhoScored pair is unavailable.
        if d.get("xg_per_match") is None and _xg_or_none(d.get("sc_xg_per_match")) is not None:
            d["xg_per_match"] = d["sc_xg_per_match"]
        if d.get("xga_per_match") is None and _xg_or_none(d.get("sc_xga_per_match")) is not None:
            d["xga_per_match"] = d["sc_xga_per_match"]

        # Fallback venue-split dari lapisan kanonik: dipakai hanya bila kunci venue
        # masih kosong (mis. liga yang tak lewat WhoScored Tier-A). Musim harus
        # cocok agar tidak memasang rate musim lalu sebagai "current".
        if (d.get("xg_home_pm") is None and d.get("xg_away_pm") is None
                and getattr(stats, "canonical_team_id", None) is not None
                and _requested_stats_season):
            try:
                from backend.core.prediction.canonical_venue_xg import canonical_venue_xg

                _canon_venue = canonical_venue_xg(
                    self.db, canonical_team_id=stats.canonical_team_id,
                    competition_name=league, season_key=str(_requested_stats_season),
                )
            except Exception:
                _canon_venue = None
            if _canon_venue:
                d.update(_canon_venue)
                d["native_xg_provider"] = "whoscored_canonical"
                logger.info(
                    "       [XGSource] %s [%s %s] canonical venue split (n/a)",
                    team_name, stats.league, d.get("season"),
                )

        # Blend dengan European competition stats jika match adalah UEFA/continental
        d = self._blend_euro_stats(
            d, team_name, league, available_as_of=available_as_of,
        )

        # Fallback xG dari MatchStatistics jika Understat tidak cover liga ini
        if d.get("xg_per_match") is None and d.get("xga_per_match") is None:
            ms_xg = self._get_xg_from_match_stats(
                team_name,
                league=league,
                season=season or self._resolve_season(league),
                cutoff_at=cutoff_at,
                exclude_match_id=exclude_match_id,
                available_as_of=available_as_of,
            )
            if ms_xg:
                d.update(ms_xg)

        # Fallback form dari match history jika Understat tidak cover liga ini
        if not d.get("form"):
            form = calculate_form(team_name, league, self.db, season=season, cutoff_at=cutoff_at)
            if form and form != "N/A":
                d["form"] = form
            else:
                # Cari form dari liga domestik (fallback lintas liga)
                domestic_form = calculate_form(team_name, stats.league, self.db, season=season, cutoff_at=cutoff_at)
                if domestic_form and domestic_form != "N/A":
                    d["form"] = domestic_form

        return d

    def _apply_goals_fallback(self, d: dict) -> dict:
        """Spread a resolved xG value to venue keys; never fabricate xG from goals.

        Prior behaviour copied goals-for/goals-against into xG/xGA for missing
        providers.  That hid coverage gaps and made a goal proxy look native.
        Missing values now survive until the PIT-safe prior-xG resolver supplies
        a labelled estimate, or are surfaced as a low-quality default.
        """
        # When an overall native or resolved estimate exists but venue splits do
        # not, the overall estimate remains a valid neutral venue baseline.
        if d.get("xg_home_pm") is None:
            d["xg_home_pm"]  = d.get("xg_per_match")
            d["xga_home_pm"] = d.get("xga_per_match")
        if d.get("xg_away_pm") is None:
            d["xg_away_pm"]  = d.get("xg_per_match")
            d["xga_away_pm"] = d.get("xga_per_match")

        return d

    def _seasonal_observed_rates(
        self,
        match: Match,
        team_name: str,
        season: str,
        league: str | None = None,
        *,
        available_as_of: datetime | None = None,
    ) -> tuple[int, dict[str, float]]:
        """Build current-season rates from completed league matches before kickoff.

        TeamStats is a live aggregate and therefore cannot be trusted for a
        historical replay.  The match table is the point-in-time source of
        truth here; the target is excluded by the strict date comparison.

        `league` = kompetisi yang di-agregasi; default kompetisi match itu
        sendiri. Untuk laga CUP, pemanggil mengirim liga DOMESTIK asal statistik
        — meng-agregasi laga cup saja menghasilkan sampel 1-2 laga yang lalu
        MENGHAPUS stats domestik yang sudah benar ditemukan fallback.
        Kunci PIT tak berubah: `cutoff_at` tetap `min(match_date, sekarang)`,
        jadi hanya laga SEBELUM kickoff yang terhitung.
        """
        if not match.match_date:
            return 0, {}
        scope_league = league or match.league
        cache_key = (
            match.id,
            team_name,
            season,
            match.match_date,
            scope_league,
            available_as_of,
        )
        cached = self._seasonal_observed_cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            season_start, _ = season_date_bounds(season)
        except (TypeError, ValueError):
            return 0, {}
        cutoff_at = min(match.match_date, _now_wib_naive())
        # Older fixture imports retained provider display labels. Only accept
        # labels that identify this exact season, never a neighbouring season
        # merely because its fixture date lies in the same calendar year.
        from backend.services.match_season_service import matching_season_labels
        season_labels = matching_season_labels(self.db, scope_league, season)
        from sqlalchemy import and_
        statistics_join = [MatchStatistics.match_id == Match.id]
        if available_as_of is not None:
            statistics_join.extend((
                MatchStatistics.updated_at.isnot(None),
                MatchStatistics.updated_at <= available_as_of,
            ))
        query = (
            self.db.query(Match, MatchStatistics)
            .outerjoin(MatchStatistics, and_(*statistics_join))
            .filter(
                Match.league == scope_league,
                (
                    (Match.season.in_(season_labels))
                    | (Match.season.is_(None))
                    | (Match.season == "")
                ),
                Match.match_date >= season_start,
                Match.match_date < cutoff_at,
                Match.status == "finished",
                Match.home_score.isnot(None),
                Match.away_score.isnot(None),
                (Match.home_team == team_name) | (Match.away_team == team_name),
            )
        )
        if available_as_of is not None:
            query = query.filter(
                # `updated_at` is mutable: fixture reconciliation can touch it
                # months after a match while its pre-existing MatchStatistics
                # remain valid PIT evidence.  `created_at` is the legacy
                # first-observed boundary; the statistics row keeps its own
                # (separate) availability filter in `statistics_join` above.
                Match.created_at.isnot(None),
                Match.created_at <= available_as_of,
            )
        rows = query.order_by(Match.match_date.desc()).all()
        if not rows:
            self._seasonal_observed_cache[cache_key] = (0, {})
            return 0, {}

        values: dict[str, list[float]] = {
            "avg_goals_for": [], "avg_goals_against": [],
            "gf_home_pm": [], "ga_home_pm": [], "gf_away_pm": [], "ga_away_pm": [],
            "xg_per_match": [], "xga_per_match": [],
            "xg_home_pm": [], "xga_home_pm": [], "xg_away_pm": [], "xga_away_pm": [],
        }
        recent: list[tuple[float, float]] = []
        recent_home: list[tuple[float, float]] = []
        recent_away: list[tuple[float, float]] = []
        # Same fixture set as the xG rates; a late scrape must not refresh the
        # underlying match date. Rows are newest first and already PIT-filtered.
        latest_xg: dict[str, datetime] = {}
        scores_before_xg = {"": 0, "_home": 0, "_away": 0}
        for historical, statistics in rows:
            is_home = historical.home_team == team_name
            goals_for = float(historical.home_score if is_home else historical.away_score)
            goals_against = float(historical.away_score if is_home else historical.home_score)
            values["avg_goals_for"].append(goals_for)
            values["avg_goals_against"].append(goals_against)
            venue_prefix = "home" if is_home else "away"
            values[f"gf_{venue_prefix}_pm"].append(goals_for)
            values[f"ga_{venue_prefix}_pm"].append(goals_against)

            xg_for = xga = None
            if statistics and statistics.home_xg is not None and statistics.away_xg is not None:
                xg_for = float(statistics.home_xg if is_home else statistics.away_xg)
                xga = float(statistics.away_xg if is_home else statistics.home_xg)
                values["xg_per_match"].append(xg_for)
                values["xga_per_match"].append(xga)
                values[f"xg_{venue_prefix}_pm"].append(xg_for)
                values[f"xga_{venue_prefix}_pm"].append(xga)
                recent.append((xg_for, xga))
                (recent_home if is_home else recent_away).append((xg_for, xga))
                latest_xg.setdefault("", historical.match_date)
                latest_xg.setdefault(f"_{venue_prefix}", historical.match_date)
            for scope in ("", f"_{venue_prefix}"):
                if scope not in latest_xg:
                    scores_before_xg[scope] += 1

        def _mean(items: list[float]) -> float | None:
            return round(sum(items) / len(items), 4) if items else None

        rates = {key: mean for key, items in values.items() if (mean := _mean(items)) is not None}
        for prefix, items in (("", recent), ("_home", recent_home), ("_away", recent_away)):
            window = items[:5]
            if window:
                rates[f"xg{prefix}_last5"] = _mean([value[0] for value in window])
                rates[f"xga{prefix}_last5"] = _mean([value[1] for value in window])
        # Goals last-five uses all completed fixtures, not only those with xG.
        goal_window = rows[:5]
        if goal_window:
            gf = [float(r.home_score if r.home_team == team_name else r.away_score) for r, _ in goal_window]
            ga = [float(r.away_score if r.home_team == team_name else r.home_score) for r, _ in goal_window]
            rates["goals_for_last5"] = _mean(gf)
            rates["goals_against_last5"] = _mean(ga)
        rates["_current_xg_matches"] = float(len(recent))
        rates["_current_home_xg_matches"] = float(len(recent_home))
        rates["_current_away_xg_matches"] = float(len(recent_away))
        for scope, count in (
            ("", len(rows)), ("_home", len(values["gf_home_pm"])),
            ("_away", len(values["gf_away_pm"])),
        ):
            rates[f"_current{scope}_score_matches"] = float(count)
            rates[f"_current{scope}_matches_since_xg"] = float(scores_before_xg[scope])
            if scope in latest_xg:
                rates[f"_current{scope}_xg_age_days"] = round(
                    (cutoff_at - latest_xg[scope]).total_seconds() / 86400, 2,
                )
        result = (len(rows), rates)
        self._seasonal_observed_cache[cache_key] = result
        return result

    def _prior_season_lambda_baseline(
        self,
        team_name: str,
        league: str,
        canonical_team_id: int | None,
        season: str,
        *,
        available_as_of: datetime | None = None,
    ) -> tuple[dict[str, float] | None, str | None, int | None, dict]:
        """Fetch same-league prior team baseline, else a prior league average."""
        prior_season = prior_season_key(season)
        if not prior_season:
            return None, None, None, {}
        cache_key = (team_name, league, canonical_team_id, season, available_as_of)
        cached = self._seasonal_prior_cache.get(cache_key)
        if cached is not None:
            return cached
        team_row = resolve_team_stats_row(
            self.db,
            team_name,
            league,
            canonical_team_id=canonical_team_id,
            preferred_season=prior_season,
            excluded_seasons=_SENTINEL_SEASONS,
            as_of=available_as_of,
        )
        if team_row and team_row.season == prior_season:
            resolved, provenance = resolve_prior_xg(self.db, team_row)
            base = self._lambda_rates_from_team_stats(team_row)
            if resolved:
                base.update(resolved)
            source = "team_prior" if not provenance.get("estimated") else "team_prior_non_goal_estimate"
            result = (base or None, source, team_row.matches_played, provenance)
            self._seasonal_prior_cache[cache_key] = result
            return result

        # Promoted/new teams: a league baseline is safer than importing a lower
        # division's rate.  Mean ignores missing/sentinel xG values per metric.
        rows_query = self.db.query(TeamStats).filter(
            TeamStats.league == league,
            TeamStats.season == prior_season,
            TeamStats.matches_played > 0,
        )
        if available_as_of is not None:
            rows_query = rows_query.filter(
                TeamStats.updated_at.isnot(None),
                TeamStats.updated_at <= available_as_of,
            )
        rows = rows_query.all()
        if not rows:
            self._seasonal_prior_cache[cache_key] = (None, None, None, {})
            return None, None, None, {}
        per_team = []
        provenance_rows = []
        for row in rows:
            rates = self._lambda_rates_from_team_stats(row)
            resolved, provenance = resolve_prior_xg(self.db, row)
            if resolved:
                rates.update(resolved)
            per_team.append(rates)
            provenance_rows.append(provenance)
        baseline: dict[str, float] = {}
        for key in LAMBDA_RATE_KEYS:
            available = [stats[key] for stats in per_team if stats.get(key) is not None]
            if available:
                baseline[key] = round(sum(available) / len(available), 4)
        prior_matches = round(sum((row.matches_played or 0) for row in rows) / len(rows))
        estimate_haircut = max((float(item.get("confidence_haircut") or 0.0) for item in provenance_rows), default=0.0)
        result = (baseline or None, "league_prior_fallback", prior_matches, {
            "source": "league_prior_fallback",
            "estimated": any(bool(item.get("estimated")) for item in provenance_rows),
            "confidence_haircut": estimate_haircut,
        })
        self._seasonal_prior_cache[cache_key] = result
        return result

    @staticmethod
    def _lambda_rates_from_team_stats(stats: TeamStats) -> dict[str, float]:
        """Extract only the persisted rates that can affect λ selection."""
        values = {key: getattr(stats, key, None) for key in LAMBDA_RATE_KEYS}
        # Do not pass legacy goal-proxy xG through the prior baseline.  Native
        # pairs are resolved centrally; estimates are overlaid by the caller.
        native_rates, _ = native_xg_rates(stats)
        for key in ("xg_per_match", "xga_per_match", "xg_home_pm", "xga_home_pm", "xg_away_pm", "xga_away_pm"):
            values[key] = native_rates.get(key) if native_rates else None
        return {
            key: float(value)
            for key, value in values.items()
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and not (key.startswith(("xg", "xga")) and value <= 0)
        }

    def _blend_one_early_season_stats(
        self,
        stats: dict,
        match: Match,
        team_name: str,
        canonical_team_id: int | None,
        *,
        log_result: bool = False,
        available_as_of: datetime | None = None,
    ) -> dict:
        # A replay can run after the competition rolls over.  Its aggregate
        # must follow the fixture's recorded season, not today's read season.
        # `match.season` is canonical for normal league fixtures; fall back to
        # the runtime resolver only for older rows that genuinely lack it.
        match_season = str(match.season or "").strip() or None
        season = match_season or self._resolve_season(match.league)
        if season is None or season in _SENTINEL_SEASONS:
            return stats
        # Statistik bisa datang dari kompetisi LAIN: untuk laga cup,
        # `_get_enriched_stats` jatuh ke liga domestik tim (fallback yang memang
        # disengaja). Agregat point-in-time dan baseline musim-lalu HARUS
        # mengikuti kompetisi asal statistik itu — kalau tidak, keduanya dihitung
        # di dalam CUP, yang sampelnya 1-2 laga dan tak punya baris TeamStats
        # musim lalu, lalu MENGHAPUS stats domestik yang sudah benar ditemukan
        # (terukur match 48715 Copa do Brasil: xG 0.79 → None, λ → default 1.3).
        # Musimnya ikut kompetisi asal juga: kalender Brasil "2026" ≠ "2026-2027"
        # yang di-resolve dari nama cup.
        stats_league = effective_stats_league(stats, match.league)
        season_for_stats = (
            match_season
            if stats_league == match.league and match_season
            else (self._resolve_season(stats_league) or season)
        )
        if stats_league != match.league:
            logger.info(
                "       [SeasonScope] %s: agregat PIT & baseline mengikuti '%s' "
                "(kompetisi match: '%s')", team_name, stats_league, match.league)
        completed_matches, observed_rates = self._seasonal_observed_rates(
            match,
            team_name,
            season_for_stats,
            league=stats_league,
            available_as_of=available_as_of,
        )
        current = dict(stats)
        current.setdefault("sc_matches_played", stats.get("matches_played"))
        current_xg_matches = int(observed_rates.get("_current_xg_matches") or 0)
        current_home_xg_matches = int(observed_rates.get("_current_home_xg_matches") or 0)
        current_away_xg_matches = int(observed_rates.get("_current_away_xg_matches") or 0)
        # Legacy TeamStats may have been refreshed after a historical kickoff.
        # Replace its lambda inputs with the as-of match aggregate where
        # available.  Arbitration candidates already carry their own PIT
        # evidence and must retain the selected provider values.
        # Match yang BELUM dimainkan tak bisa bocor lewat TeamStats: agregat itu
        # secara struktural tak mungkin memuat hasil laga yang belum terjadi.
        # Pembandingnya WIB-naive, sama frame dengan `match_date` (lihat
        # `_now_wib_naive`) — membandingkan dua frame berbeda di gate PIT adalah
        # cara paling mudah menciptakan kebocoran yang tak kelihatan.
        _is_upcoming = bool(match.match_date and match.match_date > _now_wib_naive())

        # Rate musim dari agregat PIT tunduk pada sampel minimum yang SAMA
        # seperti L5 di bawah. Tanpa ini, SATU laga ber-xG jadi `xg_home_pm` —
        # dan kolom itu input PERTAMA rantai λ. Log 23904: Rosenborg 2.98 dari
        # n=1 (xG musimnya 1.16, peringkat #10) → λ mentah 2.77 melawan tim #2.
        # Asimetrinya ada di fungsi ini juga: `_current_home_xg_matches` sudah
        # dihitung sejak awal, tapi hanya dipakai menjaga L5 — sinyal SEKUNDER
        # dijaga, input λ PRIMER tidak.
        #
        # Disaring dari `observed_rates` SEBELUM blok di bawah, supaya kedua
        # cabang PIT langsung benar tanpa cabang baru: match LAMPAU jatuh ke
        # `current[key] = None` (tak ada kebocoran TeamStats pasca-kickoff),
        # match UPCOMING mempertahankan nilai TeamStats musim penuh yang secara
        # struktural tak mungkin bocor.
        # Menyaring HANYA saat hitungannya benar-benar diketahui. Hitungan yang
        # absen bukan bukti sampel tipis — membuang nilai sah atas dasar
        # metadata yang hilang adalah arah gagal yang salah, dan pemanggil tak
        # akan pernah melihatnya. `_seasonal_observed_rates` selalu menuliskan
        # ketiga penghitung; kandidat arbitrasi/pemanggil lain belum tentu.
        _rate_count_keys = {
            "xg_per_match": "_current_xg_matches",
            "xga_per_match": "_current_xg_matches",
            "xg_home_pm": "_current_home_xg_matches",
            "xga_home_pm": "_current_home_xg_matches",
            "xg_away_pm": "_current_away_xg_matches",
            "xga_away_pm": "_current_away_xg_matches",
        }
        _thin_rates = [
            key for key, count_key in _rate_count_keys.items()
            if key in observed_rates
            and count_key in observed_rates
            and int(observed_rates.get(count_key) or 0) < _MIN_CURRENT_XG_MATCHES_FOR_RATE
        ]
        if _thin_rates:
            observed_rates = {k: v for k, v in observed_rates.items() if k not in _thin_rates}
            if log_result:
                logger.info(
                    "       [ThinXG] %s: %s ditahan (sampel < %d laga: home=%d away=%d) "
                    "→ λ pakai baseline musim penuh",
                    team_name, ", ".join(sorted(_thin_rates)),
                    _MIN_CURRENT_XG_MATCHES_FOR_RATE,
                    current_home_xg_matches, current_away_xg_matches,
                )

        if not str(current.get("stats_source") or "").startswith("arbitrated:"):
            # Do not let a refreshed live aggregate fill a missing historical
            # rate.  Missing current xG safely falls through to the prior
            # baseline (or the existing goals proxy), never to post-kickoff
            # TeamStats data.
            #
            # TAPI hanya untuk match LAMPAU. Untuk match upcoming, null-out ini
            # membuang data SAH: liga tanpa per-match xG di `match_statistics`
            # (mis. Liga Profesional — 0 dari 297 laga finished) kehilangan xG
            # musiman dari TeamStats yang tak mungkin bocor, sehingga λ jatuh ke
            # placeholder 1.3 dan GAP kehilangan sisi bertahannya. Terukur
            # 2026-08-05: 433 pertandingan upcoming di 7 liga terdampak.
            # `observed_rates` TETAP di-apply di bawah — nilai PIT yang memang
            # tersedia tetap menang; yang berhenti adalah MENGHAPUS yang tak ada.
            if not _is_upcoming:
                for key in LAMBDA_RATE_KEYS:
                    if key not in observed_rates:
                        current[key] = None
            current.update(observed_rates)
            # Distinguish local PIT rates from live/provider values retained
            # for upcoming fixtures with no local xG observations.
            current["_current_xg_rate_keys"] = [
                key for key in _rate_count_keys if key in observed_rates
            ]
        # A previous-season last-five is a historical baseline, never current
        # momentum.  Recent xG is only valid when it has enough current-season
        # match-level observations; apply this to arbitration candidates too.
        recent_minimums = {
            "xg_last5": current_xg_matches,
            "xga_last5": current_xg_matches,
            "xg_home_last5": current_home_xg_matches,
            "xga_home_last5": current_home_xg_matches,
            "xg_away_last5": current_away_xg_matches,
            "xga_away_last5": current_away_xg_matches,
        }
        for key in _RECENT_XG_KEYS:
            if recent_minimums[key] < _MIN_CURRENT_XG_MATCHES_FOR_L5:
                current[key] = None
            elif not str(current.get("stats_source") or "").startswith("arbitrated:") and key not in observed_rates:
                current[key] = None
        prior, prior_source, prior_matches, prior_xg_provenance = self._prior_season_lambda_baseline(
            team_name, stats_league, canonical_team_id, season_for_stats,
            available_as_of=available_as_of,
        )
        blended = blend_lambda_inputs(
            current,
            prior,
            completed_matches=completed_matches,
            prior_source=prior_source,
            prior_matches=prior_matches,
        )
        blended["seasonal_blend"]["recent_xg"] = {
            "minimum_matches": _MIN_CURRENT_XG_MATCHES_FOR_L5,
            "overall_matches": current_xg_matches,
            "home_matches": current_home_xg_matches,
            "away_matches": current_away_xg_matches,
            "available": current_xg_matches >= _MIN_CURRENT_XG_MATCHES_FOR_L5,
            "reason": (
                "CURRENT_SEASON_XG_READY"
                if current_xg_matches >= _MIN_CURRENT_XG_MATCHES_FOR_L5
                else "INSUFFICIENT_CURRENT_SEASON_XG"
            ),
        }
        blended["seasonal_blend"]["prior_xg"] = prior_xg_provenance
        # This is passed to the market-selection adapter, where it is applied
        # uniformly to every reported market confidence AND read by
        # `_resolve_xga` to decide whether xGA may pass the native-model gate.
        # Both consumers ask "did estimated content reach these numbers?", so
        # the field must answer that — not merely "was the prior an estimate".
        # `applied_confidence_haircut` owns that distinction for production and
        # for the historical replay tool alike.
        blended["xg_estimate_confidence_haircut"] = applied_confidence_haircut(
            blended["seasonal_blend"], prior_xg_provenance.get("confidence_haircut"),
        )
        if isinstance(blended.get("_source_arbitration"), dict):
            blended["_source_arbitration"]["seasonal_blend"] = blended["seasonal_blend"]
        _prior_only_rates = [
            key for key, source in blended["seasonal_blend"]["metrics"].items()
            if source == "prior_only"
        ]
        if log_result:
            meta = blended["seasonal_blend"]
            logger.info(
                "       [SeasonBaseline] %s: current=%sm (100%%) | prior_fallback=%s (%s) | xG=%s | L5=%s(%s/%s)",
                team_name,
                meta["current_completed_matches"],
                ",".join(_prior_only_rates) or "none",
                meta["prior_source"] or "unavailable",
                meta["metrics"].get("xg_per_match", "unavailable"),
                "ready" if meta["recent_xg"]["available"] else "disabled",
                meta["recent_xg"]["overall_matches"],
                meta["recent_xg"]["minimum_matches"],
            )
        return self._apply_goals_fallback(blended)

    def _apply_early_season_blending(
        self,
        match: Match,
        home_stats: dict,
        away_stats: dict,
        source_arbitration,
        *,
        available_as_of: datetime | None = None,
    ) -> tuple[dict, dict]:
        """Apply seasonal blending to production, legacy, and shadow candidates."""
        home_args = (match, match.home_team, match.home_canonical_team_id)
        away_args = (match, match.away_team, match.away_canonical_team_id)
        raw_legacy_home = (
            source_arbitration.legacy_home_stats
            if source_arbitration and source_arbitration.legacy_home_stats
            else home_stats
        )
        raw_legacy_away = (
            source_arbitration.legacy_away_stats
            if source_arbitration and source_arbitration.legacy_away_stats
            else away_stats
        )
        legacy_home = self._blend_one_early_season_stats(
            raw_legacy_home, *home_args, log_result=True,
            available_as_of=available_as_of,
        )
        legacy_away = self._blend_one_early_season_stats(
            raw_legacy_away, *away_args, log_result=True,
            available_as_of=available_as_of,
        )
        if not source_arbitration:
            return legacy_home, legacy_away

        source_arbitration.legacy_home_stats = legacy_home
        source_arbitration.legacy_away_stats = legacy_away
        if source_arbitration.resolved_home_stats and source_arbitration.resolved_away_stats:
            source_arbitration.resolved_home_stats = self._blend_one_early_season_stats(
                source_arbitration.resolved_home_stats, *home_args,
                available_as_of=available_as_of,
            )
            source_arbitration.resolved_away_stats = self._blend_one_early_season_stats(
                source_arbitration.resolved_away_stats, *away_args,
                available_as_of=available_as_of,
            )

        for mode, (candidate_home, candidate_away) in list(source_arbitration.candidate_mode_stats.items()):
            source_arbitration.candidate_mode_stats[mode] = (
                self._blend_one_early_season_stats(
                    candidate_home, *home_args,
                    available_as_of=available_as_of,
                ),
                self._blend_one_early_season_stats(
                    candidate_away, *away_args,
                    available_as_of=available_as_of,
                ),
            )

        if source_arbitration.production_selected:
            return source_arbitration.resolved_home_stats or legacy_home, source_arbitration.resolved_away_stats or legacy_away
        return legacy_home, legacy_away

    def _get_xg_from_match_stats(
        self,
        team_name: str,
        last_n: int = 10,
        *,
        league: str | None = None,
        season: str | None = None,
        cutoff_at: datetime | None = None,
        exclude_match_id: int | None = None,
        available_as_of: datetime | None = None,
    ) -> dict:
        """
        Hitung rata-rata xG/xGA dari tabel match_statistics untuk tim ini.
        Dipakai sebagai fallback ketika Understat tidak cover liga (misal Greek Super League).
        """
        from sqlalchemy import or_
        query = (
            self.db.query(Match, MatchStatistics)
            .join(MatchStatistics, Match.id == MatchStatistics.match_id)
            .filter(
                Match.status == "finished",
                or_(Match.home_team == team_name, Match.away_team == team_name),
                MatchStatistics.home_xg.isnot(None),
            )
        )
        if league:
            query = query.filter(Match.league == league)
        if season:
            try:
                season_start, season_end = season_date_bounds(season)
            except (TypeError, ValueError):
                return {}
            query = query.filter(Match.match_date >= season_start, Match.match_date <= season_end)
        if cutoff_at is not None:
            query = query.filter(Match.match_date < cutoff_at)
        if available_as_of is not None:
            query = query.filter(
                # A later fixture sync must not erase an xG observation that
                # was available pre-cutoff.  Fixture first observation and
                # xG observation are independent provenance boundaries.
                Match.created_at.isnot(None),
                Match.created_at <= available_as_of,
                MatchStatistics.updated_at.isnot(None),
                MatchStatistics.updated_at <= available_as_of,
            )
        if exclude_match_id is not None:
            query = query.filter(Match.id != exclude_match_id)
        rows = query.order_by(Match.match_date.desc()).limit(last_n).all()
        if not rows:
            return {}

        xg_vals, xga_vals = [], []
        for match, ms in rows:
            if match.home_team == team_name:
                xg_vals.append(ms.home_xg)
                xga_vals.append(ms.away_xg)
            else:
                xg_vals.append(ms.away_xg)
                xga_vals.append(ms.home_xg)

        xg_vals  = [v for v in xg_vals  if v is not None]
        xga_vals = [v for v in xga_vals if v is not None]

        result = {}
        if xg_vals:
            result["xg_per_match"]  = round(sum(xg_vals)  / len(xg_vals),  3)
            result["xg_last5"]      = round(sum(xg_vals[:5]) / len(xg_vals[:5]), 3) if xg_vals[:5] else None
        if xga_vals:
            result["xga_per_match"] = round(sum(xga_vals) / len(xga_vals), 3)
            result["xga_last5"]     = round(sum(xga_vals[:5]) / len(xga_vals[:5]), 3) if xga_vals[:5] else None

        if result:
            logger.info(
                "       xG from MatchStats (%s matches, league=%s, season=%s, PIT=%s): %s xG=%s xGA=%s",
                len(xg_vals), league or "any", season or "any",
                cutoff_at.isoformat() if cutoff_at else "none", team_name,
                result.get("xg_per_match"), result.get("xga_per_match"),
            )
        return result

    def _get_standing(
        self,
        team_name: str,
        league: str,
        *,
        season: str | None = None,
        canonical_team_id: int | None = None,
        cutoff_at: datetime | None = None,
        historical_strict: bool = False,
    ) -> dict | None:
        if historical_strict:
            return None
        from backend.services.team_identity_service import (
            identity_team_names,
            normalize_team_name,
        )

        query = self.db.query(Standing).filter(Standing.league == league)
        if season is not None:
            query = query.filter(Standing.season == season)
        if cutoff_at is not None:
            query = query.filter(Standing.updated_at <= cutoff_at)
        rows = query.order_by(Standing.updated_at.desc(), Standing.id.desc()).all()
        accepted_names = {team_name, *identity_team_names(self.db, canonical_team_id)}
        normalized_names = {normalize_team_name(name) for name in accepted_names if name}
        standing = next(
            (row for row in rows if normalize_team_name(row.team_name) in normalized_names),
            None,
        )
        if not standing:
            return None
        return {
            "position": standing.position,
            "points": standing.points,
            "goal_difference": standing.goal_difference,
            "source": {
                "competition_key": standing.league,
                "season_key": standing.season,
                "team_name": standing.team_name,
                "updated_at": standing.updated_at.isoformat() if standing.updated_at else None,
            },
        }

    def _get_match_stats_avg(
        self,
        team_name: str,
        league: str,
        last_n: int = 10,
        *,
        season: str | None = None,
        cutoff_at: datetime | None = None,
        exclude_match_id: int | None = None,
    ) -> dict:
        """Compatibility adapter to the canonical scoped-history loader."""
        return scoped_match_stats_average(
            self.db,
            team_name=team_name,
            competition_key=league,
            season_key=season,
            cutoff_at=cutoff_at,
            exclude_match_id=exclude_match_id,
            last_n=last_n,
        )

    def _get_h2h(self, home_team: str, away_team: str, *, cutoff_at: datetime | None = None) -> list[dict]:
        """Return the canonical H2H sample shared with prompt WS features."""
        from backend.services.ws_team_features_service import get_h2h_records

        return get_h2h_records(
            home_team,
            away_team,
            db=self.db,
            n_last=5,
            cutoff_at=cutoff_at,
        )

    @staticmethod
    def _assess_l5(home_stats: dict, away_stats: dict, league: str | None,
                   runtime: dict | None = None) -> dict:
        """REPORT-ONLY (audit L5, 2026-06-14): pisahkan L5 PROCESS (xG/xGA) vs L5 RESULT
        (W/D/L). Tidak mengubah λ/conf — cuma transparansi: apa yg masuk λ vs confidence.

        Fakta pipeline (di-audit): L5 PROCESS xG (venue-split) MASUK λ via _apply_l5_momentum
        (weight 0.30, atau 0.50 PL/SerieA/LaLiga; cap ±20%). L5 xGA defensif TIDAK masuk λ
        (cuma base-λ pakai xGA season + prompt). L5 RESULT (W/D/L) TIDAK masuk λ — hanya
        confidence cap (_bad_form_flag di market_service) + prompt. Opponent-adjusted result
        + recency-decay ditangani DC-ratings (goals MLE, NT comp-weighted), bukan W/D/L.
        """
        _HV = {"Premier League", "Serie A", "La Liga"}
        _l5w = 0.50 if league in _HV else 0.30

        def _proc(s):
            xg5, xgpm = s.get("xg_last5"), s.get("xg_pm") or s.get("xg_per_match")
            xga5, xgapm = s.get("xga_last5"), s.get("xga_pm") or s.get("xga_per_match")
            off = round((xg5 / xgpm - 1) * 100, 1) if xg5 and xgpm and xgpm > 0 else None
            deff = round((xgapm / xga5 - 1) * 100, 1) if xga5 and xgapm and xga5 > 0 else None  # +=improving
            return {"xg_last5": xg5, "xga_last5": xga5,
                    "off_momentum_pct": off, "def_momentum_pct": deff}

        def _res(s):
            form = (s.get("form") or "").replace(" ", "")
            w = form.count("W"); d = form.count("D"); l = form.count("L")
            n = w + d + l
            return {"wdl": f"{w}W-{d}D-{l}L", "n": n, "points": w * 3 + d,
                    "ppg": round((w * 3 + d) / n, 2) if n else None}

        hp, ap = _proc(home_stats), _proc(away_stats)
        hr, ar = _res(home_stats), _res(away_stats)
        rt = runtime or {}
        _l5def = rt.get("l5_def") or {}
        _fdis = rt.get("l5_form_disagreement") or {}
        _ladj = rt.get("l5_adjusted") or {}
        _ha = (home_stats.get("l5_adjusted") or {})
        _aa = (away_stats.get("l5_adjusted") or {})
        _def_on = bool(_l5def.get("enabled"))
        # L5 result tipis (≤1 menang) = komponen _bad_form_flag (confidence cap, BUKAN λ)
        _conf_component = {"home_l5_wins": home_stats.get("form", "").count("W"),
                           "away_l5_wins": away_stats.get("form", "").count("W")}
        return {
            "l5_process_score": {"home": hp, "away": ap},
            "l5_result_score": {"home": hr, "away": ar},
            # L5 defensive xGA → opponent λ (PRODUCTION capped)
            "l5_xga_defensive_score": {"home": hp.get("def_momentum_pct"), "away": ap.get("def_momentum_pct")},
            "l5_def_multiplier_home": _l5def.get("home_mult", 1.0),
            "l5_def_multiplier_away": _l5def.get("away_mult", 1.0),
            "l5_def_used_in_lambda": _def_on,
            "lambda_before_l5_def": {"home": _l5def.get("lam_home_before"), "away": _l5def.get("lam_away_before")},
            "lambda_after_l5_def": {"home": _l5def.get("lam_home_after"), "away": _l5def.get("lam_away_after")},
            # L5 adjusted form (confidence/report only)
            "l5_adjusted_form_score_home": _ha.get("adjusted_l5_points"),
            "l5_adjusted_form_score_away": _aa.get("adjusted_l5_points"),
            "l5_form_opponent_adjusted": bool(_ha.get("opponent_adjusted")),
            "form_disagreement_flag": bool(_fdis.get("flag")),
            "form_disagreement_haircut": _fdis.get("haircut", 0.0),
            "l5_used_in_lambda": {
                "xg_last5_attacking": {"used": True, "weight": _l5w, "cap_pct": 20,
                                      "via": "_apply_l5_momentum (venue-split)"},
                "xga_last5_defensive": {"used": _def_on, "cap": "±0.03 (NT ±0.02)",
                                        "via": "opponent λ multiplier"},
                "wdl_result": {"used": False, "note": "W/D/L tak masuk λ (by design)"},
                "opponent_adjusted_recency": {"used": True, "via": "DC-ratings (goals MLE+decay), "
                                              "NT comp-weighted — bukan W/D/L"},
            },
            "l5_used_in_confidence": {
                "wdl_bad_form_cap": {"applies_to": "1x2", "component": _conf_component,
                                     "note": "cap 0.57 bila Home fav & home_l5_wins≤1 & match ketat"},
                "adjusted_form": {"applies_to": "report/disagreement", "source": _ha.get("form_adjustment_source")},
                "form_disagreement_haircut": {"applies_to": "1x2", "value": _fdis.get("haircut", 0.0)},
            },
            "l5_reason": (
                f"L5 PROCESS xG→λ (w={_l5w}, cap±20%); L5 xGA defensif→OPPONENT λ "
                f"(used={_def_on}, mult H={_l5def.get('home_mult',1.0)}/A={_l5def.get('away_mult',1.0)}); "
                f"W/D/L→confidence(_bad_form)+report (adj form H={_ha.get('adjusted_l5_points')}/"
                f"A={_aa.get('adjusted_l5_points')}, disagreement={bool(_fdis.get('flag'))}); "
                f"opponent-adj result via DC-ratings (goals)."
            ),
        }

    @staticmethod
    def _assess_data_quality(home_stats: dict, away_stats: dict, market_odds: dict | None,
                             home_lineup: dict | None, away_lineup: dict | None,
                             league: str) -> dict:
        """Audit #6: nilai kualitas data di balik prediksi — dulu fallback chain
        (λ default 1.3, xG absen, season fallback, tanpa odds) menghasilkan prediksi
        ber-confidence normal TANPA tanda. Field `data_quality` di response bikin
        prediksi miskin-data ketahuan oleh konsumen (UI/harness).

        Tier (deterministik): LOW = λ default / sampel <5 / stats kosong;
        MEDIUM = tanpa odds / xG estimate / sampel <10 / stats dari liga lain /
        NB off (variance absen); HIGH = sisanya. Lineup absen = catatan saja.
        """
        issues: list[str] = []

        def _lam_source(st: dict, side: str) -> str:
            """Sumber λ SEBENARNYA, mengikuti rantai produksi (`llm_service`:1329):
              adj_lambda → xg_{side}_pm → xg_per_match → 1.3

            Recent xG is a once-only multiplier after this source selection;
            it is deliberately not eligible as the base lambda itself.

            Dua koreksi terhadap versi lama, keduanya kelas "label melaundry
            default jadi sesuatu yang terdengar canggih":

            **`dc_lambda` BUKAN sumber λ.** Ia tidak ada di rantai seleksi sama
            sekali — DC di-BLEND setelahnya (`λ = (1−w)·λ_lama + w·λ_dc`).
            Melaporkannya sebagai sumber membuat baris ber-λ placeholder tampak
            beralaskan DC-ratings padahal separuh λ-nya konstanta hardcoded.

            **`adj_lambda` bukan sumber INDEPENDEN.** Kedua penulisnya
            (`_compute_adjusted_lambdas` :2073 dan `[AdjSkip-DC]` :718) memakai
            rantai xG yang sama dengan terminal `1.3`. Jadi bila TAK SATU PUN
            kunci xG terisi, nilai yang tersimpan di `adj_lambda` PASTI turunan
            placeholder. Terukur 2026-08-02 di match 23564/23571 (Liga BetPlay):
            sisi tanpa xG melaporkan `opponent_adj`, dan tier hanya jadi LOW
            karena kebetulan `matches_played=2` — di atas ambang itu placeholder
            akan lolos tanpa tanda sama sekali.

            Deteksinya sengaja lewat PROPERTI DATA (rantai xG kosong atau tidak),
            bukan dengan menambah flag yang harus diingat penulis λ — dua kali
            sebelumnya di repo ini cacatnya justru daftar/enum yang harus
            dirawat manusia (`_XGA_LEAGUES`, tag ws-vs-proxy).
            """
            chain = (f"xg_{side}_pm", "xg_per_match")
            first_xg = next((k for k in chain if st.get(k)), None)
            if st.get("adj_lambda") is not None:
                return "opponent_adj" if first_xg else "DEFAULT_1.3"
            return first_xg or "DEFAULT_1.3"

        src_h = _lam_source(home_stats, "home")
        src_a = _lam_source(away_stats, "away")
        # Sisi mana yang λ-nya placeholder, dan apakah blend DC-ratings memberi
        # sinyal NYATA di sisi itu. DC = MLE opponent-adjusted dari hasil riil,
        # jadi placeholder + DC ≠ placeholder telanjang: λ finalnya separuh
        # ter-informasi. Dibedakan supaya tier tetap bermakna — mem-LOW-kan
        # keduanya membuat 94 sisi upcoming berlabel sama dan tandanya kehilangan
        # daya beda (alarm fatigue = cara lain sebuah peringatan gagal).
        _placeholder_sides = [
            (side, st) for side, st, src in
            (("home", home_stats, src_h), ("away", away_stats, src_a))
            if src == "DEFAULT_1.3"
        ]
        _lam_placeholder = bool(_placeholder_sides)
        _dc_rescued = _lam_placeholder and all(
            st.get("dc_lambda") for _, st in _placeholder_sides
        )
        mp_min = min(home_stats.get("matches_played") or 0, away_stats.get("matches_played") or 0)

        # ── Blend musim lalu: `matches_played` SENGAJA hanya menghitung musim berjalan
        # (`seasonal_stats_blend.py:98` — itu benar, ia hitungan bukan rate; merata-
        # ratakan "1" dan "32" tak bermakna). Tapi memvonis tier dari angka mentah itu
        # membuat label BERBOHONG tentang bukti di balik λ: match 23565 dilaporkan
        # "sampel sangat kecil (min matches_played=1)" padahal `seasonal_blend` di dict
        # yang SAMA menyimpan prior_weight=0.90 atas musim penuh 32 laga.
        # Pola perbaikan = `lambda_placeholder`/`dc_blend_active`: pisahkan "sampel tipis"
        # dari "sampel tipis TANPA penyelamat", supaya tandanya tak kehilangan daya beda
        # (alarm fatigue = cara lain sebuah peringatan gagal).
        # Ambang prior memakai `_MIN_MATCHES_FOR_COMPETITION_STATS` yang SUDAH ada,
        # bukan knob baru.
        def _prior_backing(stats: dict) -> int:
            sb = stats.get("seasonal_blend") or {}
            if not sb.get("prior_source") or not (sb.get("prior_weight") or 0) > 0:
                return 0
            return int(sb.get("prior_matches") or 0)

        _prior_h, _prior_a = _prior_backing(home_stats), _prior_backing(away_stats)
        # KEDUA sisi harus tertopang: λ dipakai berpasangan, jadi satu sisi yang benar-
        # benar kosong tetap menentukan kualitas prediksi (doktrin sama dgn gate xGA
        # yang mensyaratkan kedua sisi tepercaya, bukan salah satu).
        _blend_rescued = min(_prior_h, _prior_a) >= _MIN_MATCHES_FOR_COMPETITION_STATS
        _prior_min = min(_prior_h, _prior_a)
        has_xg = bool(home_stats.get("xg_per_match")) and bool(away_stats.get("xg_per_match"))
        xg_proxy = has_xg and (
            home_stats.get("xg_per_match") == home_stats.get("avg_goals_for")
            and away_stats.get("xg_per_match") == away_stats.get("avg_goals_for")
        )
        has_var = bool(home_stats.get("var_goals_home") or home_stats.get("var_goals_overall")) and \
                  bool(away_stats.get("var_goals_away") or away_stats.get("var_goals_overall"))
        has_odds = market_odds is not None
        src_mismatch = (
            effective_stats_league(home_stats, league) != league
            or effective_stats_league(away_stats, league) != league
        )

        tier = "high"
        if _lam_placeholder and not _dc_rescued:
            issues.append(
                "λ pakai default 1.3 (rantai xG kosong, tanpa penyelamat DC-ratings) — "
                f"sisi: {', '.join(s for s, _ in _placeholder_sides)}"
            )
            tier = "low"
        if mp_min < 5 and not _blend_rescued:
            issues.append(f"sampel sangat kecil (min matches_played={mp_min})")
            tier = "low"
        if tier != "low":
            if _lam_placeholder and _dc_rescued:
                issues.append(
                    "λ mentah = placeholder 1.3 (rantai xG kosong); hanya blend "
                    "DC-ratings yang membawa sinyal — "
                    f"sisi: {', '.join(s for s, _ in _placeholder_sides)}"
                )
                tier = "medium"
            if mp_min < 5 and _blend_rescued:
                # Bukan "sampel sangat kecil": λ-nya sebagian besar diturunkan dari
                # musim lalu yang lengkap. Tetap MEDIUM, tidak HIGH — data musim lalu
                # memang bukti yang lebih lemah untuk musim ini (rotasi skuad,
                # promosi/degradasi, ganti pelatih), dan cap early-season 0.60 di
                # market_service memang seharusnya tetap menggigit.
                issues.append(
                    f"musim berjalan baru {mp_min} laga — λ ditopang blend musim lalu "
                    f"(min {_prior_min} laga prior)"
                )
                tier = "medium"
            if not has_odds:
                issues.append("tanpa odds pasar — edge berbasis konstanta/league-avg")
                tier = "medium"
            if not has_xg:
                issues.append("xG absen")
                tier = "medium"
            elif xg_proxy:
                # Sejak 75c1ced `_apply_goals_fallback` TAK LAGI menyalin gol ke
                # kolom xG, jadi kesamaan nilai ini bukan lagi jejak jalur baca —
                # sumbernya sekarang DB/scraper yang menulis gol ke kolom xG
                # (mis. `nt_service` menulis `xga_per_match = avg_goals_against`
                # secara harfiah). Deteksinya tetap berguna: doktrin
                # no-fabrication berlaku dari mana pun proxy itu berasal.
                issues.append("xG identik dengan rata-rata gol (proxy di level data, bukan xG riil)")
                tier = "medium"
            elif max(
                float(home_stats.get("xg_estimate_confidence_haircut") or 0.0),
                float(away_stats.get("xg_estimate_confidence_haircut") or 0.0),
            ) > 0:
                issues.append("baseline xG musim lalu adalah estimate non-goal (confidence haircut aktif)")
                tier = "medium"
            # Ambang `mp_min < 10` -> MEDIUM DIHAPUS 2026-10-14 (keputusan operator):
            # xG/xGA musim berjalan dipakai apa adanya tanpa minimal laga. Penjaga
            # yang tersisa adalah `mp_min < 5` (sampel sangat kecil -> LOW) di atas.

            blend_sources = {
                (home_stats.get("seasonal_blend") or {}).get("prior_source"),
                (away_stats.get("seasonal_blend") or {}).get("prior_source"),
            }
            if "league_prior_fallback" in blend_sources:
                issues.append("baseline musim lalu memakai rata-rata liga (tim tanpa histori liga)")
                tier = "medium"
            if src_mismatch:
                issues.append(
                    f"stats dari kompetisi lain (home:{home_stats.get('stats_source')}, "
                    f"away:{away_stats.get('stats_source')})"
                )
                tier = "medium"
            if not has_var:
                issues.append("variance absen — NB off, Poisson murni")
                tier = "medium"
        if not (home_lineup or away_lineup):
            issues.append("lineup belum tersedia (info saja, tak menurunkan tier)")

        xg_evidence = {
            side: assess_xg_evidence(st, side, minimum_matches=_MIN_CURRENT_XG_MATCHES_FOR_RATE)
            for side, st in (("home", home_stats), ("away", away_stats))
        }
        xg_blocking, xg_advisory = [], []
        for side, evidence in xg_evidence.items():
            blocking = evidence["blocking_reason_codes"]
            advisory = evidence["advisory_reason_codes"]
            xg_blocking.extend(blocking)
            xg_advisory.extend(advisory)
            if blocking:
                tier = "low"
            elif tier == "high" and any(not code.endswith("_EVIDENCE_UNKNOWN") for code in advisory):
                tier = "medium"
            if blocking or advisory:
                issues.append(
                    f"xG {side}: sample={evidence['sample_matches']}/{evidence['score_matches']} "
                    f"age_days={evidence['age_days']} missing_recent={evidence['matches_since_xg']} "
                    f"({', '.join([*blocking, *advisory])})"
                )

        return {
            "tier": tier,
            "xg_evidence": xg_evidence,
            "xg_gate": {
                "policy": "xg_sample_freshness_v1",
                "blocking_reason_codes": xg_blocking,
                "advisory_reason_codes": xg_advisory,
            },
            "lambda_source": {"home": src_h, "away": src_a},
            # Dipisah dari `lambda_source` dengan sengaja: `lambda_source` menjawab
            # "λ mentah diambil dari kunci mana", sedangkan dua field ini menjawab
            # "apakah λ itu placeholder, dan apakah ada yang menyelamatkannya".
            # Menjejalkan DC ke dalam `lambda_source` (perilaku lama, "dc_ratings")
            # justru yang membuat placeholder tak terlihat.
            "lambda_placeholder": _lam_placeholder,
            "dc_blend_active": bool(home_stats.get("dc_lambda") or away_stats.get("dc_lambda")),
            "min_matches": mp_min,
            # Dipisah dari `min_matches` dengan sengaja, alasan yang sama seperti
            # `dc_blend_active` dipisah dari `lambda_source`: `min_matches` menjawab
            # "berapa laga MUSIM INI", sedangkan dua field ini menjawab "apakah angka
            # itu benar-benar seluruh bukti di balik λ". Menjejalkannya ke `min_matches`
            # (mis. melaporkan 32) justru akan menyembunyikan bahwa musim berjalan tipis.
            "seasonal_blend_rescued": _blend_rescued,
            "prior_matches_min": _prior_min,
            "has_odds": has_odds,
            "has_xg": has_xg and not xg_proxy,
            "nb_active": has_var,
            "issues": issues,
        }

    def _build_prediction_rows(self, match_id: int, result: dict) -> list[Prediction]:
        """Bangun objek Prediction dari result dict — TRANSIENT (tidak di-add ke session).
        Dipakai _save_predictions (persist) dan _evaluate_backtest mode no-persist."""
        mapping = {
            "1x2": lambda d: d.get("prediction", ""),
            "asian_handicap": lambda d: f"{d.get('side', '')} {d.get('line', '')}",
            "over_under": lambda d: f"{d.get('prediction', '')} {d.get('line', '')}",
            "btts": lambda d: d.get("prediction", ""),
            "eu_handicap": lambda d: f"{d.get('side', '')} {d.get('line', '')}",
            "double_chance": lambda d: d.get("prediction", ""),   # "1X"/"X2"/"12"
        }
        rows = []
        for pred_type, value_fn in mapping.items():
            pred_data = result.get(pred_type)
            if not pred_data:
                continue
            rows.append(Prediction(
                match_id=match_id,
                prediction_type=pred_type,
                prediction_value=value_fn(pred_data).strip(),
                confidence=pred_data.get("confidence"),
                # pre-Platt (tier table + gates/caps) — sumber refit Platt;
                # None utk jalur single-shot LLM (tak lewat _python_select_markets)
                raw_confidence=pred_data.get("raw_confidence"),
                model_probability=pred_data.get("model_probability"),
                probability_policy_version=(pred_data.get("probability_policy_version") or "ou_total_distribution_v1") if pred_type == "over_under" else pred_data.get("probability_policy_version"),
                is_gated=bool(pred_data.get("gated")),
                execution_status=pred_data.get("execution_status"),
                quote_source=pred_data.get("quote_source"),
                entry_odds=pred_data.get("entry_odds"),
                reasoning=pred_data.get("reasoning"),
                ollama_model=self.model,
            ))
        return rows

    def _save_predictions(self, match_id: int, result: dict) -> list[str]:
        rows = self._build_prediction_rows(match_id, result)
        for prediction in rows:
            self.db.add(prediction)
        self.db.commit()
        return [r.prediction_type for r in rows]

    def _extract_predictions(self, result: dict) -> dict:
        keys = ["1x2", "asian_handicap", "over_under", "btts", "eu_handicap", "double_chance"]
        return {k: result[k] for k in keys if k in result}

    def get_backtest_summary(self, league: str | None = None) -> dict:
        """
        Evaluasi semua finished matches yang punya predictions di DB.
        Return: per-market accuracy + overall + match-by-match list.
        """
        q = self.db.query(Match).filter(Match.status == "finished")
        if league:
            q = q.filter(Match.league == league)
        finished = q.all()

        results = []
        per_market: dict[str, dict] = {}

        for match in finished:
            if match.home_score is None or match.away_score is None:
                continue
            preds = self.db.query(Prediction).filter(Prediction.match_id == match.id).all()
            if not preds:
                continue

            bt = self._evaluate_backtest(match.id, match)
            results.append({
                "match_id":     match.id,
                "home_team":    match.home_team,
                "away_team":    match.away_team,
                "match_date":   match.match_date.isoformat() if match.match_date else None,
                "league":       match.league,
                "actual_score": bt["actual_score"],
                "correct":      bt["correct"],
                "evaluable":    bt["evaluable"],
                "accuracy_pct": bt["accuracy_pct"],
                "markets":      bt["markets"],
            })

            for mkt, mdata in bt["markets"].items():
                if mkt not in per_market:
                    per_market[mkt] = {"correct": 0, "evaluable": 0}
                if mdata["correct"] is not None:
                    per_market[mkt]["evaluable"] += 1
                    if mdata["correct"]:
                        per_market[mkt]["correct"] += 1

        for mkt in per_market:
            ev = per_market[mkt]["evaluable"]
            c  = per_market[mkt]["correct"]
            per_market[mkt]["accuracy_pct"] = round(c / ev * 100) if ev > 0 else None

        total_correct   = sum(r["correct"] for r in results)
        total_evaluable = sum(r["evaluable"] for r in results)

        return {
            "total_matches":         len(results),
            "total_evaluable":       total_evaluable,
            "total_correct":         total_correct,
            "overall_accuracy_pct":  round(total_correct / total_evaluable * 100) if total_evaluable > 0 else None,
            "per_market":            per_market,
            "matches":               sorted(results, key=lambda r: r.get("match_date") or "", reverse=True),
            "league_filter":         league,
        }

    def _evaluate_backtest(self, match_id: int, match: Match, result: dict | None = None) -> dict:
        """
        Evaluasi semua prediksi vs hasil aktual untuk satu match.
        result: bila diberikan (mode no-persist), evaluasi dari Prediction TRANSIENT
        yang dibangun dari result dict — DB tidak disentuh. None = baca dari DB.
        Return dict lengkap: per-market result + summary.
        """
        hs  = match.home_score
        as_ = match.away_score
        # Paper arm settlement is a separate, deterministic side effect only
        # once a match is final.  It neither rewrites normal predictions nor
        # creates any real-money action.
        if result is None and match.status == "finished" and hs is not None and as_ is not None:
            try:
                from backend.services.paper_trading_settlement_service import settle_match_snapshots
                settle_match_snapshots(self.db, match)
            except Exception as _paper_settlement_exc:
                self.db.rollback()
                logger.warning("[PaperTrading] settlement unavailable (non-critical): %s", _paper_settlement_exc)
        actual_1x2    = "Home" if hs > as_ else "Draw" if hs == as_ else "Away"
        actual_total  = hs + as_
        actual_btts   = hs > 0 and as_ > 0

        if result is not None:
            predictions = self._build_prediction_rows(match_id, result)  # transient, no db.add
        else:
            predictions = (
                self.db.query(Prediction)
                .filter(Prediction.match_id == match_id)
                .all()
            )

        markets = {}
        correct = 0
        evaluable = 0

        for pred in predictions:
            was = self._evaluate_prediction(match, pred)
            markets[pred.prediction_type] = {
                "predicted":  pred.prediction_value,
                "confidence": pred.confidence,
                "correct":    was,
                "reasoning":  pred.reasoning,
            }
            if was is not None:
                evaluable += 1
                if was:
                    correct += 1

        return {
            "actual_score": f"{hs}-{as_}",
            "actual_1x2":   actual_1x2,
            "actual_total": actual_total,
            "actual_btts":  actual_btts,
            "markets":      markets,
            "correct":      correct,
            "evaluable":    evaluable,
            "accuracy_pct": round(correct / evaluable * 100) if evaluable > 0 else None,
        }

    def _evaluate_prediction(self, match: Match, pred: Prediction) -> bool | None:
        """Evaluasi apakah prediksi benar berdasarkan hasil aktual."""
        hs = match.home_score
        as_ = match.away_score

        if hs is None or as_ is None:
            return None

        actual_1x2 = "Home" if hs > as_ else "Draw" if hs == as_ else "Away"
        total_goals = hs + as_
        btts_actual = hs > 0 and as_ > 0

        if pred.prediction_type == "1x2":
            return pred.prediction_value == actual_1x2

        if pred.prediction_type == "over_under":
            # Format: "Over 2.5" atau "Under 3"
            parts = pred.prediction_value.split()
            if len(parts) == 2:
                direction, line = parts[0], float(parts[1])
                fraction = round(abs(line) % 1, 2)
                if fraction in {0.25, 0.75}:
                    # Boolean AccuracyLog cannot represent half-win/half-loss.
                    return None
                if fraction == 0.0 and total_goals == line:
                    # Whole-number Asian total: exact line is a push/refund.
                    return None
                if direction == "Over":
                    return total_goals > line
                elif direction == "Under":
                    return total_goals < line
            return None

        if pred.prediction_type == "btts":
            return (pred.prediction_value == "Yes") == btts_actual

        if pred.prediction_type == "double_chance":
            # 1X = Home∪Draw, X2 = Draw∪Away, 12 = Home∪Away
            sel = (pred.prediction_value or "").strip()
            covered = {"1X": {"Home", "Draw"}, "X2": {"Draw", "Away"},
                       "12": {"Home", "Away"}}.get(sel)
            return (actual_1x2 in covered) if covered else None

        if pred.prediction_type in ("asian_handicap", "eu_handicap"):
            # Format: "Home -1" / "Away +0.5" / "Home -0.75" / "Away +0.25"
            parts = pred.prediction_value.split()
            if len(parts) != 2:
                return None
            side = parts[0]
            try:
                line = float(parts[1])
            except ValueError:
                return None
            if side not in ("Home", "Away"):
                return None

            def _adj(l):
                return (hs + l) - as_ if side == "Home" else (as_ + l) - hs

            if pred.prediction_type == "asian_handicap":
                # Deteksi quarter ball: desimal .25 atau .75
                frac = abs(abs(line) % 1)
                is_quarter = abs(frac - 0.25) < 0.01 or abs(frac - 0.75) < 0.01

                if is_quarter:
                    # Quarter ball = half bet pada (line-0.25) dan (line+0.25)
                    # Per Asian Handicap rules: stake split 50/50 antara dua leg adjacent
                    low, high = line - 0.25, line + 0.25
                    ad_low, ad_high = _adj(low), _adj(high)
                    is_whole_low  = abs(low  - round(low))  < 1e-9
                    is_whole_high = abs(high - round(high)) < 1e-9
                    push_low  = is_whole_low  and abs(ad_low)  < 1e-9
                    push_high = is_whole_high and abs(ad_high) < 1e-9
                    win_low   = ad_low  > 1e-9
                    win_high  = ad_high > 1e-9

                    if win_low  and win_high:  return True   # full win
                    if not win_low and not push_low and not win_high and not push_high:
                        return False  # full lose
                    # Half win: satu leg menang, satu leg push/void → net profit = True
                    if (win_low and push_high) or (push_low and win_high):
                        return True
                    # Half lose: satu leg kalah, satu leg push/void → net loss = False
                    if (not win_low and not push_low and push_high) or (push_low and not win_high and not push_high):
                        return False
                    # Fallback: tidak bisa dievaluasi
                    return None
                else:
                    # Half line (-0.5, -1.5) atau whole line (-1, -2)
                    adj_diff = _adj(line)
                    if abs(adj_diff) < 1e-9:
                        return None  # push (whole line)
                    return adj_diff > 0
            else:  # eu_handicap (3-way): draw setelah handicap = prediksi salah
                return _adj(line) > 0

        return None
