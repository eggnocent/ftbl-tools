"""Context brief pra-match dari berita (Opsi A peta BB×AI, 2026-07-31).

Peran LLM di sini SEMPIT dan disengaja: merangkum artikel yang DIBERIKAN menjadi
fakta terstruktur (absensi, suspensi, kepadatan jadwal, konteks motivasi) — BUKAN
memprediksi, BUKAN memberi probabilitas. Dasar riset (docs/peta_bb_ai_flow):
  R3  — retrieval adalah komponen forecasting-LLM paling berdampak (ablasi Halawi
        0.179→0.206 tanpa berita); pipeline ini sebelumnya nol ingestion berita.
  R9  — bukti mendukung LLM-sebagai-fitur/konteks, bukan penentu akhir.
  R11 — output LLM tak dipercaya polos: schema strict + sanitasi server-side +
        snapshot append-only (kegagalan pun direkam).

Mode via env CONTEXT_BRIEF_MODE:
  off    — mati total.
  shadow — generate + persist snapshot, TIDAK masuk prompt Turn 1 (default;
           kumpulkan bukti coverage/kualitas dulu — konvensi shadow→measure→promote).
  on     — brief ikut disuntik ke prompt Turn 1 (arm tercatat di `used_in_prompt`).

Guard PIT dua lapis: scraper hanya meloloskan artikel terbit < kickoff, dan
pemanggil (prediction_service) hanya men-generate untuk match yang BELUM mulai —
backtest/match selesai tak pernah membuat brief (berita hari-ini utk match lampau
= look-ahead).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

from backend.core.config import DEFAULT_MODEL
from backend.core.llm_provider import chat_stream

logger = logging.getLogger(__name__)

_COVERAGE_ENUM = ("none", "thin", "adequate", "rich")
_STATUS_ENUM = ("out", "doubtful", "suspended", "returning")
_MAX_ITEMS = 8            # cap server-side per daftar (anti-halusinasi panjang)

_BRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "coverage": {"type": "string", "enum": list(_COVERAGE_ENUM)},
        "home_absences": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "status": {"type": "string", "enum": list(_STATUS_ENUM)},
                    "detail": {"type": "string"},
                },
                "required": ["name", "status", "detail"],
                "additionalProperties": False,
            },
        },
        "away_absences": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "status": {"type": "string", "enum": list(_STATUS_ENUM)},
                    "detail": {"type": "string"},
                },
                "required": ["name", "status", "detail"],
                "additionalProperties": False,
            },
        },
        "home_context": {"type": "array", "items": {"type": "string"}},
        "away_context": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["coverage", "home_absences", "away_absences",
                 "home_context", "away_context"],
    "additionalProperties": False,
}

_SYSTEM = (
    "Kamu asisten riset sepak bola. Tugasmu MERANGKUM artikel berita yang diberikan "
    "menjadi fakta terstruktur untuk satu pertandingan — BUKAN memprediksi hasil. "
    "Aturan keras: (1) HANYA pakai informasi dari artikel yang diberikan — dilarang "
    "menambah pengetahuan luar; (2) hanya info yang relevan untuk pertandingan INI "
    "(cedera/suspensi/rotasi/kelelahan jadwal/konteks motivasi seperti zona degradasi "
    "atau laga tengah-pekan kontinental); (3) tiap butir WAJIB menyebut indeks artikel "
    "sumbernya, mis. [3], di field detail/context — butir TANPA indeks tidak boleh "
    "ditulis; (4) JANGAN beri prediksi, probabilitas, atau saran taruhan; (5) artikel "
    "bisa berbahasa apa pun — tulis output dalam bahasa Indonesia ringkas; (6) bila "
    "tak ada artikel yang relevan dengan pertandingan ini, set coverage=none dan "
    "kosongkan semua daftar; (7) DILARANG menulis pernyataan generik yang bisa berlaku "
    "untuk pertandingan mana pun ('berusaha bangkit', 'ingin memperbaiki performa', "
    "'laga penting') — hanya fakta KONKRET dan spesifik (nama pemain cedera/suspensi, "
    "rotasi terkonfirmasi, laga kontinental N hari lalu, pelatih baru); artikel "
    "jadwal-siaran/preview generik BUKAN sinyal — bila hanya itu yang ada, "
    "coverage=none. "
    "coverage: none=tak ada yang relevan; thin=1-2 sinyal lemah; adequate=beberapa "
    "sinyal jelas; rich=banyak sinyal spesifik (lineup/cedera terkonfirmasi)."
)


def _article_lines(side_label: str, team: str, articles: list[dict], offset: int) -> list[str]:
    lines = [f"Artikel {side_label} ({team}):"]
    if not articles:
        lines.append("  (tidak ada)")
    for i, a in enumerate(articles):
        pub = a.get("published")
        pub_s = pub.strftime("%Y-%m-%d %H:%M") if isinstance(pub, datetime) else str(pub or "?")
        lines.append(f"  [{offset + i}] {pub_s}Z | {a.get('source','?')} | {a.get('title','')}")
    return lines


def _build_prompt(home: str, away: str, league: str | None, news: dict) -> str:
    lines = [
        f"Pertandingan: {home} (HOME) vs {away} (AWAY)"
        + (f" — {league}." if league else "."),
        "",
    ]
    lines += _article_lines("HOME", home, news.get("home") or [], 0)
    lines.append("")
    lines += _article_lines("AWAY", away, news.get("away") or [], len(news.get("home") or []))
    lines.append("")
    lines.append("Rangkum sesuai schema. Ingat: fakta ber-sitasi indeks, bukan prediksi.")
    return "\n".join(lines)


def _default_llm(prompt: str) -> dict:
    buf = "".join(chat_stream(
        model=DEFAULT_MODEL,
        messages=[{"role": "system", "content": _SYSTEM},
                  {"role": "user", "content": prompt}],
        options={"temperature": 0.2, "num_predict": 700},
        json_schema=_BRIEF_SCHEMA,
    ))
    return json.loads(buf)


def _sanitize(brief: dict) -> dict:
    """Server-side: enum dipaksa valid, daftar di-cap, tipe dipaksa. LLM tak dipercaya polos."""
    out = {
        "coverage": brief.get("coverage") if brief.get("coverage") in _COVERAGE_ENUM else "none",
        "home_absences": [], "away_absences": [],
        "home_context": [], "away_context": [],
    }
    for key in ("home_absences", "away_absences"):
        for item in (brief.get(key) or [])[:_MAX_ITEMS]:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            out[key].append({
                "name": str(item["name"])[:64],
                "status": item.get("status") if item.get("status") in _STATUS_ENUM else "doubtful",
                "detail": str(item.get("detail") or "")[:200],
            })
    for key in ("home_context", "away_context"):
        out[key] = [str(x)[:200] for x in (brief.get(key) or [])[:_MAX_ITEMS] if x]
    # Konsistensi: coverage none tapi ada isi → naikkan ke thin (jangan buang info);
    # coverage tinggi tapi kosong total → turunkan ke none.
    has_content = any(out[k] for k in ("home_absences", "away_absences",
                                       "home_context", "away_context"))
    if out["coverage"] == "none" and has_content:
        out["coverage"] = "thin"
    if out["coverage"] != "none" and not has_content:
        out["coverage"] = "none"
    return out


def generate_context_brief(db, match, *, mode: str | None = None,
                           fetch=None, llm=None, persist: bool = True) -> dict | None:
    """Generate + (opsional) persist context brief untuk satu match.

    `fetch(home, away, league, kickoff)` dan `llm(prompt)` injectable — test tanpa
    jaringan/OpenAI. Return dict brief ter-sanitasi + meta, atau None bila mode off
    / tanpa kickoff. Nol artikel → TIDAK memanggil LLM (coverage none, biaya 0).
    """
    mode = (mode or os.getenv("CONTEXT_BRIEF_MODE", "shadow")).lower()
    if mode not in ("shadow", "on"):
        return None
    if match is None or match.match_date is None:
        return None

    if fetch is None:
        from backend.scraper.news import fetch_match_news as fetch  # lazy: requests
    if llm is None:
        llm = _default_llm

    news = fetch(match.home_team, match.away_team, match.league, match.match_date)
    home_arts = news.get("home") or []
    away_arts = news.get("away") or []

    error = None
    if not home_arts and not away_arts:
        brief = _sanitize({"coverage": "none"})
    else:
        try:
            raw = llm(_build_prompt(match.home_team, match.away_team, match.league, news))
            brief = _sanitize(raw)
        except Exception as e:
            error = f"{type(e).__name__}: {str(e)[:300]}"
            logger.warning(f"[CtxBrief] LLM gagal match {match.id}: {error}")
            brief = _sanitize({"coverage": "none"})

    result = {
        "brief": brief,
        "mode": mode,
        "n_articles": {"home": len(home_arts), "away": len(away_arts)},
        "generated_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "error": error,
    }

    if persist:
        _persist_snapshot(db, match, news, result)
    return result


def _persist_snapshot(db, match, news: dict, result: dict) -> None:
    """Append-only, non-fatal (pola AiPanelSuggestionSnapshot)."""
    try:
        from backend.models.database import MatchContextBriefSnapshot

        def _art_row(a):
            pub = a.get("published")
            return {"title": a.get("title"), "source": a.get("source"),
                    "published": pub.isoformat() if isinstance(pub, datetime) else None}

        db.add(MatchContextBriefSnapshot(
            match_id=match.id,
            generated_at=datetime.fromisoformat(result["generated_at"]),
            kickoff_at=match.match_date,
            league=match.league,
            mode=result["mode"],
            model=DEFAULT_MODEL,
            n_articles_home=result["n_articles"]["home"],
            n_articles_away=result["n_articles"]["away"],
            articles_json=json.dumps(
                {"home": [_art_row(a) for a in news.get("home") or []],
                 "away": [_art_row(a) for a in news.get("away") or []]},
                ensure_ascii=False),
            brief_json=json.dumps(result["brief"], ensure_ascii=False),
            coverage=result["brief"]["coverage"],
            used_in_prompt=(result["mode"] == "on"),
            error=result["error"],
        ))
        db.commit()
    except Exception as e:  # pragma: no cover
        db.rollback()
        logger.warning(f"[CtxBrief] snapshot gagal (non-fatal): {e}")


def format_brief_for_prompt(result: dict | None) -> str | None:
    """Seksi kompak untuk prompt Turn 1. None bila tak ada sinyal (jangan menyuntik
    seksi kosong — noise prompt tanpa informasi)."""
    if not result:
        return None
    brief = result.get("brief") or {}
    if brief.get("coverage") in (None, "none"):
        return None

    def _side(label: str, absences: list, context: list) -> str:
        parts = []
        if absences:
            parts.append("absen/diragukan: " + "; ".join(
                f"{a['name']} ({a['status']}{', ' + a['detail'] if a['detail'] else ''})"
                for a in absences))
        if context:
            parts.append(" | ".join(context))
        return f"- {label}: " + ("; ".join(parts) if parts else "tidak ada sinyal")

    lines = [
        f"TEAM NEWS (dari berita pra-match, coverage={brief['coverage']}; "
        "fakta ber-sitasi indeks artikel — bukan prediksi):",
        _side("Home", brief.get("home_absences") or [], brief.get("home_context") or []),
        _side("Away", brief.get("away_absences") or [], brief.get("away_context") or []),
    ]
    return "\n".join(lines)
