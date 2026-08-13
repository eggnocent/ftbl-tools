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
  off    — mati total. **DEFAULT sejak 2026-08-01.**
  shadow — generate + persist snapshot, TIDAK masuk prompt Turn 1.
  on     — brief ikut disuntik ke prompt Turn 1 (arm tercatat di `used_in_prompt`).

Kenapa default `off` dan bukan `shadow`: fase shadow→measure sudah DIJALANKAN
sampai tuntas (korpus 44 match / 22 liga) dan jawabannya negatif — dari 20 absensi
hanya ~1-2 yang genuin, sisanya karangan atau salah kategori (transfer, pelatih
baru, kandidat debut), dan plafon inputnya sendiri rendah (1,8% judul membawa
kosakata berita-tim). Shadow yang terus menyala berarti membayar median 9,6s /
p90 33,1s per predict match upcoming untuk hasil yang langsung dibuang. Modul ini
SENGAJA dipertahankan utuh — pertanyaan berikutnya (ambil BODY artikel, bukan
judul) memakai fondasi yang sama; yang dimatikan cuma jalan otomatisnya.

Guard PIT dua lapis: scraper hanya meloloskan artikel terbit < kickoff, dan
pemanggil (prediction_service) hanya men-generate untuk match yang BELUM mulai —
backtest/match selesai tak pernah membuat brief (berita hari-ini utk match lampau
= look-ahead).
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

from backend.core.config import DEFAULT_MODEL
from backend.core.llm_provider import chat_stream
from backend.core.llm_runtime_policy import execute_canonical
from backend.core.prediction_llm_budget import PredictionLLMBudget

logger = logging.getLogger(__name__)

_COVERAGE_ENUM = ("none", "thin", "adequate", "rich")
_STATUS_ENUM = ("out", "doubtful", "suspended", "returning")
_MAX_ITEMS = 8            # cap server-side per daftar (anti-halusinasi panjang)
_CITE_RE = re.compile(r"\[(\d{1,2})\]")   # sitasi indeks artikel, mis. "[3]"

# Sitasi = FIELD `src`, bukan penanda "[3]" di dalam prosa. Diukur: konvensi teks
# inline TIDAK dipatuhi gpt-4o-mini — dari 43 brief korpus pertama, LLM menghasilkan
# absensi benar & spesifik (mis. "Insigne, cedera hamstring lawan DC United 26 Jul")
# tapi nyaris tak pernah menulis indeksnya, sehingga enforcement berbasis regex
# membuang justru sinyal yang valid (A/B satu match: 2 absensi + 1 konteks → 0).
# Field wajib di strict json_schema dipatuhi karena decoder-nya yang memaksa,
# bukan kepatuhan prompt. Bentuk lama tetap diterima saat sanitasi (snapshot lama).
_ABSENCE_ITEM = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "status": {"type": "string", "enum": list(_STATUS_ENUM)},
        "detail": {"type": "string"},
        "src": {"type": "integer"},       # indeks artikel sumber
    },
    "required": ["name", "status", "detail", "src"],
    "additionalProperties": False,
}
_CONTEXT_ITEM = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "src": {"type": "integer"},
    },
    "required": ["text", "src"],
    "additionalProperties": False,
}

_BRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "coverage": {"type": "string", "enum": list(_COVERAGE_ENUM)},
        "home_absences": {"type": "array", "items": _ABSENCE_ITEM},
        "away_absences": {"type": "array", "items": _ABSENCE_ITEM},
        "home_context": {"type": "array", "items": _CONTEXT_ITEM},
        "away_context": {"type": "array", "items": _CONTEXT_ITEM},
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
    "atau laga tengah-pekan kontinental); (3) tiap butir WAJIB mengisi field `src` "
    "dengan indeks artikel sumbernya (angka dalam kurung siku di daftar artikel) — "
    "butir yang tak bisa ditelusuri ke satu artikel tidak boleh ditulis; (4) JANGAN beri prediksi, probabilitas, atau saran taruhan; (5) artikel "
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


def _cited_indices(text: str) -> list[int]:
    """Indeks artikel yang dikutip butir ini, mis. 'cedera [3]' → [3]."""
    return [int(m) for m in _CITE_RE.findall(text or "")]


def _resolve_src(item: Any, text: str, n_articles: int) -> int | None:
    """Indeks artikel sumber butir ini, atau None bila tak bisa ditelusuri.

    Dua bentuk diterima: field terstruktur `src` (bentuk produksi — dipaksa oleh
    strict json_schema) dan penanda "[3]" di dalam prosa (bentuk lama, dipertahankan
    supaya snapshot & fixture pra-2026-07-31 tetap terbaca). Indeks di luar rentang
    ditolak sama seperti tak ada sitasi: itu tanda LLM mengarang rujukan, dan butir
    yang tak bisa diaudit balik ke sumbernya tak boleh masuk prompt prediksi.
    """
    if n_articles <= 0:
        return None
    if isinstance(item, dict):
        raw = item.get("src")
        if isinstance(raw, bool):          # bool itu subclass int — jangan diterima
            raw = None
        if isinstance(raw, (int, float)) and 0 <= int(raw) < n_articles:
            return int(raw)
    for i in _cited_indices(text):
        if 0 <= i < n_articles:
            return i
    return None


# v1 = sitasi inline "[n]"; v2 = field `src` wajib; v3 = + grounding nama ke judul;
# v4 = + dedup absensi per nama (duplikat liputan tak lagi jadi butir terpisah).
_SANITIZER_VERSION = 4

_PLACEHOLDER_NAME_RE = re.compile(
    r"^(pemain|player|jugador|spieler|joueur)\s*\d*$|^\W*$", re.I)


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s or "")
                   if not unicodedata.combining(c)).lower()


def _name_grounded(name: str, title: str) -> bool:
    """Nama pemain WAJIB muncul di judul artikel yang dirujuk butir ini.

    Uji objektif, bukan penilaian: `src` yang valid hanya membuktikan indeksnya
    ada, BUKAN bahwa artikelnya mendukung klaimnya. Audit 20 absensi hasil korpus
    pertama: hanya 8 yang namanya muncul di judul rujukannya, dan di antara 12
    sisanya ada karangan telak — "Insigne cedera" merujuk judul *Match Preview*,
    dua pemain Paraguay merujuk judul *skor akhir*, plus tiga butir bernama
    harfiah "Pemain 1/2/3" (judulnya menyebut "kehilangan tiga pemain" tanpa nama,
    lalu LLM mengarang nomornya).

    Trade-off diambil SADAR: klaim yang benar tapi hanya ada di BODY artikel ikut
    terbuang (kita cuma memanen judul). Untuk model taruhan, absensi PALSU jauh
    lebih mahal daripada absensi yang terlewat — yang palsu menggeser λ ke arah
    yang salah dengan percaya diri, yang terlewat cuma mengembalikan kita ke
    keadaan tanpa fitur ini.
    """
    if _PLACEHOLDER_NAME_RE.match((name or "").strip()):
        return False
    t = _strip_accents(title)
    # Cocokkan per-token: nama keluarga cukup, tapi token ≤2 huruf diabaikan
    # supaya "Jr"/inisial tak memicu kecocokan palsu.
    return any(len(tok) > 2 and tok in t
               for tok in _strip_accents(name).replace("-", " ").split())


def _sanitize(brief: dict, n_articles: int = 0, enforce_citation: bool = True,
              titles: list[str] | None = None) -> dict:
    """Server-side: enum dipaksa valid, daftar di-cap, tipe dipaksa, SITASI di-enforce.

    `n_articles` = jumlah artikel yang benar-benar diberikan ke LLM (home+away).
    `titles` = judul artikel terurut sesuai indeks `src`; bila diberikan, absensi
    di-cek grounding-nya ke judul rujukan (lihat `_name_grounded`). Tanpa itu
    pengecekan grounding dilewati — bentuk lama tetap terbaca.
    `enforce_citation=False` hanya untuk jalur tanpa artikel (brief kosong) dan test
    unit sanitasi murni.
    """
    out = {
        "coverage": brief.get("coverage") if brief.get("coverage") in _COVERAGE_ENUM else "none",
        "home_absences": [], "away_absences": [],
        "home_context": [], "away_context": [],
    }
    dropped = 0
    duped = 0
    for key in ("home_absences", "away_absences"):
        # Satu pemain = SATU butir. Berita absensi lazim diberitakan ulang oleh
        # banyak outlet (korpus: Bonansea muncul 3× dari artikel [5]/[8]/[10] yang
        # isinya sama) — tanpa dedup, prompt membaca "tiga pemain absen" dan
        # metrik `absences_total` yang jadi dasar gerbang promote ikut
        # menggelembung ke arah optimis. Dedup per SISI, bukan global: nama sama
        # di dua tim adalah dua orang.
        seen_names: set[str] = set()
        for item in (brief.get(key) or [])[:_MAX_ITEMS]:
            if not isinstance(item, dict) or not item.get("name"):
                dropped += 1
                continue
            detail = str(item.get("detail") or "")[:200]
            src = _resolve_src(item, detail, n_articles)
            if enforce_citation and src is None:
                dropped += 1
                continue
            if (enforce_citation and titles is not None and src is not None
                    and not _name_grounded(str(item["name"]), titles[src]
                                           if src < len(titles) else "")):
                dropped += 1
                continue
            name = str(item["name"])[:64]
            name_key = _strip_accents(name).strip()
            row = {
                "name": name,
                "status": item.get("status") if item.get("status") in _STATUS_ENUM else "doubtful",
                "detail": detail,
            }
            if src is not None:
                row["src"] = src
            if name_key in seen_names:
                duped += 1
                # Pertahankan detail TERPANJANG: outlet yang meliput ulang sering
                # lebih informatif ("esguince, ≥3 minggu") daripada yang pertama
                # terbit ("injured, out against X"). Urutan artikel bukan urutan
                # kualitas, jadi jangan sekadar ambil yang pertama.
                prev = next(r for r in out[key]
                            if _strip_accents(r["name"]).strip() == name_key)
                if len(detail) > len(prev.get("detail") or ""):
                    prev.update(row)
                continue
            seen_names.add(name_key)
            out[key].append(row)
    for key in ("home_context", "away_context"):
        kept = []
        for x in (brief.get(key) or [])[:_MAX_ITEMS]:
            if not x:
                continue
            # Bentuk baru: {"text":…, "src":n}. Bentuk lama: string polos.
            text = str(x.get("text") or "" if isinstance(x, dict) else x)[:200]
            if not text:
                continue
            src = _resolve_src(x, text, n_articles)
            if enforce_citation and src is None:
                dropped += 1
                continue
            # Sitasi disimpan DI DALAM teks: hilir (prompt, UI, audit) memperlakukan
            # konteks sebagai string, dan rujukannya harus ikut ke mana pun teks itu
            # dibawa — bukan tertinggal di field terpisah yang gampang tercecer.
            if src is not None and src not in _cited_indices(text):
                text = f"{text} [{src}]"
            kept.append(text)
        out[key] = kept
    out["_dropped_uncited"] = dropped
    out["_dropped_duplicate"] = duped
    # Penanda rezim aturan. Snapshot dari versi berbeda TAK BOLEH dicampur jadi
    # satu bukti: korpus v1 (sitasi inline) & v2 (src wajib, belum ber-grounding)
    # memuat absensi yang kini akan ditolak, dan laporan coverage sempat membaca
    # korpus itu sebagai "SIAP promote". Alat ukur harus tahu umur aturannya.
    out["_sanitizer_version"] = _SANITIZER_VERSION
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
                           fetch=None, llm=None, persist: bool = True,
                           llm_budget: PredictionLLMBudget | None = None) -> dict | None:
    """Generate + (opsional) persist context brief untuk satu match.

    `fetch(home, away, league, kickoff)` dan `llm(prompt)` injectable — test tanpa
    jaringan/OpenAI. Return dict brief ter-sanitasi + meta, atau None bila mode off
    / tanpa kickoff. Nol artikel → TIDAK memanggil LLM (coverage none, biaya 0).
    """
    mode = (mode or os.getenv("CONTEXT_BRIEF_MODE", "off")).lower()
    if mode not in ("shadow", "on"):
        return None
    if match is None or match.match_date is None:
        return None

    if fetch is None:
        from backend.scraper.news import fetch_match_news as fetch  # lazy: requests
    if llm is None:
        def llm(prompt: str):
            return execute_canonical(
                lambda: _default_llm(prompt), critical=False, budget=llm_budget,
                purpose="context_brief", priority="P3", logical_id=f"context_brief:{match.id}",
            )[0]

    news = fetch(match.home_team, match.away_team, match.league, match.match_date)
    home_arts = news.get("home") or []
    away_arts = news.get("away") or []

    error = None
    if not home_arts and not away_arts:
        brief = _sanitize({"coverage": "none"}, enforce_citation=False)
    else:
        try:
            raw = llm(_build_prompt(match.home_team, match.away_team, match.league, news))
            brief = _sanitize(
                raw, n_articles=len(home_arts) + len(away_arts),
                titles=[a.get("title", "") for a in home_arts + away_arts])
        except Exception as e:
            error = f"{type(e).__name__}: {str(e)[:300]}"
            logger.warning(f"[CtxBrief] LLM gagal match {match.id}: {error}")
            brief = _sanitize({"coverage": "none"}, enforce_citation=False)

    # `_dropped_uncited` = butir yang DIBUANG karena tak ber-sitasi valid. Dipisah
    # dari brief supaya payload brief tetap bersih, tapi tetap tersimpan → kepatuhan
    # sitasi LLM bisa diukur dari korpus, bukan ditebak.
    dropped = brief.pop("_dropped_uncited", 0)
    duped = brief.pop("_dropped_duplicate", 0)
    sanitizer_version = brief.pop("_sanitizer_version", _SANITIZER_VERSION)
    result = {
        "brief": brief,
        "dropped_uncited": dropped,
        "dropped_duplicate": duped,
        "sanitizer_version": sanitizer_version,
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
            brief_json=json.dumps(
                {**result["brief"],
                 "_dropped_uncited": result.get("dropped_uncited", 0),
                 "_dropped_duplicate": result.get("dropped_duplicate", 0),
                 "_sanitizer_version": result.get("sanitizer_version")},
                ensure_ascii=False),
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
