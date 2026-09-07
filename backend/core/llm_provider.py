"""
LLM provider abstraction — switch between Ollama (lokal) dan OpenAI-compatible API via env var.

Set LLM_PROVIDER=openai untuk pakai jalur OpenAI-compatible (OpenAI asli, DeepSeek,
Azure, proxy apa pun — LLM_PROVIDER memilih WIRE FORMAT, bukan vendor; vendor
ditentukan OPENAI_BASE_URL). LLM_PROVIDER=ollama (default) untuk lokal.
Call site pakai chat_stream(model, messages, options) → Iterator[str] (yield token).
"""

import json
import os
import logging
from contextvars import ContextVar
from typing import Iterator
from backend.core.prediction_llm_budget import reserve_nested_provider_attempt
from backend.core.deepseek_compliance import sanitize_provider_payload

from .config import _ollama_client

logger = logging.getLogger(__name__)

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "ollama").lower()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL") or None

# DeepSeek adalah backend OpenAI-compatible (bukan LLM_PROVIDER baru — lihat docstring
# modul), tapi API-nya beda dari OpenAI asli di DUA hal yang gagal SENYAP kalau tak
# ditangani secara eksplisit:
#   (1) endpoint MENOLAK `max_completion_tokens` (400) — mau `max_tokens`, kebalikan
#       dari fix gpt-5.4-mini yang justru menolak `max_tokens`. Nama param yang benar
#       jelas TERGANTUNG endpoint tujuan, bukan model — makanya dialek dideteksi dari
#       base_url, satu-satunya sinyal yang benar2 menunjuk ke server mana request
#       mendarat (bukan daftar nama model yang harus diingat manusia — kelas bug yang
#       sama dengan _XGA_LEAGUES).
#   (2) TIDAK ADA response_format json_schema strict — hanya json_object (+ syarat kata
#       "json" & contoh format di prompt, per dokumentasi resmi DeepSeek). Lihat
#       _inject_json_mode_hint di bawah.
_DEEPSEEK_DIALECT = bool(OPENAI_BASE_URL and "deepseek.com" in OPENAI_BASE_URL)


def provider_identity() -> str:
    """Return the vendor identity, not merely the OpenAI-compatible wire type.

    Treatment isolation and compliance bind to the provider that receives the
    request.  ``LLM_PROVIDER=openai`` only describes the transport dialect, so
    it must not make a DeepSeek deployment look like an OpenAI treatment.
    """
    return "deepseek" if _DEEPSEEK_DIALECT else LLM_PROVIDER

# V4 (flash/pro) reasoning — DINYALAKAN by default (keputusan user 2026-08-05,
# diambil setelah seluruh bukti di bawah disampaikan; default di KODE, bukan .env,
# karena .env gitignored → keputusan di sana tak terekam di version control).
#
# Riwayat: attempt pertama nemu content KOSONG total di match 23567 (2026-08-04,
# budget 600-2000 habis di <think>…</think>). Root cause bukan "thinking jelek",
# tapi headroom token STATIS yang ketebak-tebak — panjang trace <think> tak terduga
# (reasoning_effort "medium" bahkan bisa truncate di prompt sama persis yg "low"/
# "high" lolos). SUDAH diperbaiki: DEEPSEEK_THINKING_TOKEN_HEADROOM 3000→8000 +
# _call_with_truncation_retry (deteksi finish_reason=="length", sinyal PASTI, bukan
# JSONDecodeError generik). Live A/B pasca-fix (n=4+2 ulang): 0/6 gagal, 0/6 pick
# akhir berubah arah; dua kegagalan asli (23559 LLM hilang total, 22925 pick kebalik
# ke Draw lewat fallback rusak) KEDUANYA lenyap.
#
# YANG BELUM TERBUKTI, dan harus tetap disadari: bahwa reasoning bikin pick lebih
# AKURAT. A/B membuktikan "tidak lagi gagal", bukan itu. Ongkosnya terukur: latensi
# Turn1 5-7s → 18-60s, completion token ~190 → ~2.700 (±14×).
#
# YANG PERLU DIPANTAU (n masih terlalu kecil untuk menyimpulkan): di tes paling awal
# (n=2) conviction naik `moderate`→`strong` di 2 dari 6 perbandingan dan TIDAK PERNAH
# turun. Bila pola itu sistematis ia menggelembungkan confidence pipeline-wide, sebab
# conviction memberi makan gate (Home-skeptic butuh `!= "lean"`, Scenario D). A/B
# 4-match berikutnya menunjukkan pick identik, jadi ini "perlu diukur", BUKAN
# "terbukti bermasalah" — periksa lewat korpus `turn1_vote_snapshot` +
# `canonical_conviction` saat menumpuk.
#
# INTERAKSI: menyalakan ini otomatis mematikan jalur strict tool-calling (DeepSeek
# menolak thinking + tool_choice dgn HTTP 400) — lihat guard di chat_structured_logprobs.
# Rollback = DEEPSEEK_THINKING_ENABLED=0, satu baris.
DEEPSEEK_THINKING_ENABLED: bool = os.getenv("DEEPSEEK_THINKING_ENABLED", "1").lower() in ("1", "true", "yes")
# Headroom TERPISAH (bukan pengali) — thinking butuh token SEBELUM jawaban; ditambahkan
# di atas num_predict caller supaya budget jawaban yang sudah dituning per pemanggil
# (600 Turn1, 1600-2000 single-shot) tetap utuh, bukan ikut membengkak/menyusut proporsional.
# Default 13000 (3000 → 8000 pada 2026-08-05, → 13000 pada 2026-08-07). Riwayat:
# headroom 3000 KONSISTEN kepotong di percobaan pertama pada 5/5 live test Turn1
# (retry-escalation ke 9000 selalu yang akhirnya sukses) → base 3000 bukan "kadang
# kurang", tapi HAMPIR SELALU kurang utk prompt Turn1.
#
# 8000 → 13000 diturunkan dari DISTRIBUSI terukur, bukan tebakan defensif lagi.
# 228 panggilan ber-`[usage]` di logs/backend.log (2026-08-04→07), disaring ke
# prompt 2000-4500 token (= profil Turn1, n=154): p50 4.466 · p90 7.846 · p95 8.799
# · p99 11.034 · max 11.742. Budget efektif lama = 8000 + num_predict 600 = 8.600,
# yaitu ANTARA p90 dan p95 → 5,8% completion sukses melewatinya, dan hitungan
# warning truncation-nya sendiri ~11% (25 warning; selisihnya wajar — retry di-sample
# ulang jadi trace-nya bisa lebih pendek).
#
# 13000 → 20000 (masih 2026-08-07, beberapa jam kemudian): 13.600 TERBUKTI TERLALU
# MEPET dalam SATU run. Match 47291, 11 panggilan, nol truncation — tapi satu sampel
# vote mendarat di 13.571 token = **29 token (0,21%) di bawah plafon**. Max observed
# melompat 11.742 → 13.571 (+15,6%) hanya dari 11 panggilan → sampel n=154 di atas
# belum pernah menyentuh ekor kanannya, dan "margin 16%" itu habis sekali jalan.
# Distribusi terkini (n=165): p50 4.570 · p90 8.108 · p95 8.804 · p99 11.742 · max
# 13.571. Pelajaran yang SAMA dengan lantai-noise LLM di cutover gpt-5.4-mini (2
# sampel dikira cukup, ternyata butuh 6): ekor tak bisa diestimasi dari sampel yang
# belum pernah menyentuhnya.
#
# KENAPA 20000, bukan angka bulat lain: budget Turn1 jadi 20.600 — **di bawah 21.500
# yang sudah TERBUKTI diterima API** (eskalasi retry 2026-08-07 di match 47290 balas
# HTTP 200 pada budget itu). Jadi batas provider tidak ditebak, dipakai nilai yang
# sudah tervalidasi lapangan. Margin ~52% di atas max observed.
#
# YANG TAK BISA DIBUKTIKAN dan wajib dipantau: bahwa thinking DeepSeek tidak MEMUAI
# mengisi budget yang diberikan. Buktinya terkontaminasi seleksi — panggilan ber-budget
# 21.500 hanya terjadi pada trace yang memang sudah panjang, jadi tak bisa dibandingkan
# adil. Yang bisa dikatakan: retry di 21.500 menghasilkan 9.879-11.742, jauh di bawah
# plafonnya (= tak ada tanda memuai sampai penuh). Sinyal bahaya = median completion
# Turn1 ikut NAIK signifikan pasca-perubahan ini; kalau itu terjadi, turunkan lagi.
#
# KENAPA INI NYARIS GRATIS: `max_tokens` itu PLAFON, bukan target — trace pendek
# tetap berhenti sendiri dan ditagih apa adanya. Yang dibayar hari ini justru lebih
# mahal: response yang kepotong DIBUANG UTUH (_call_with_truncation_retry memanggil
# ULANG dari nol, bukan melanjutkan), jadi satu truncation = token attempt-1 hangus
# TAPI TETAP DITAGIH + wall-clock-nya hilang. Terukur di match 47290 (2026-08-07):
# attempt-1 8.600 token / 530 detik dibuang, retry sukses 8.804 token / 73 detik →
# Turn 1 kanonik 604,6s untuk pekerjaan yang muat dalam ~73s. Eskalasi retry sudah
# lama menaikkan budget ke 21.500 (8.600 × 2,5) dan DITERIMA API, jadi 13.600 sudah
# terbukti sah di sisi provider — kita cuma berhenti membayar percobaan pertama yang
# sia-sia untuk sampainya ke sana.
#
# Yang TIDAK berubah: retry-on-truncation tetap jaring pengaman utk trace yg lebih
# panjang dari 20.600 (eskalasi ×2,5 → 51.500), bukan mekanisme koreksi UTAMA.
# Yang TIDAK dijanjikan: ini memotong LATENSI EKOR (kasus truncation), BUKAN latensi
# thinking itu sendiri — Turn1 tetap puluhan detik. Varians throughput provider juga
# di luar kendali knob ini: di 47290 attempt-1 jalan ~16 tok/s sementara retry-nya
# ~120 tok/s pada prompt & model yang SAMA. Bukti bahwa keduanya terpisah: di 47291
# Turn1 kanonik selesai 70,8s dgn completion 7.300 — di bawah budget LAMA 8.600, jadi
# panggilan itu akan sukses sekali jalan di setelan lama juga. Yang benar-benar
# diselamatkan headroom di run itu adalah 2 dari 10 sampel vote (9.299 & 13.571).
DEEPSEEK_THINKING_TOKEN_HEADROOM: int = int(os.getenv("DEEPSEEK_THINKING_TOKEN_HEADROOM", "20000"))

# Strict function-calling (endpoint /beta) — jaminan schema setara json_schema strict
# OpenAI, TAPI terverifikasi empiris (2026-08-04): logprobs KOSONG saat dikombinasikan
# dgn tool_choice yang dipaksa (beda dari json_object+hint di endpoint biasa, yang logprobs-nya
# jalan). Turn 1 (satu-satunya caller chat_structured_logprobs) BUTUH logprobs untuk
# conviction empiris (fire ~9% match, leverage tertinggi — CLAUDE.md). Jadi TRADE-OFF
# nyata, bukan strict upgrade: skema kuat vs sinyal conviction. Default OFF supaya call
# ber-want_logprobs=True (mayoritas produksi) tetap pakai json_object+hint (logprobs
# hidup) — strict tool dipakai OTOMATIS hanya utk call yang MEMANG tak minta logprobs
# (free win, nol trade-off). Set 1 utk selalu prioritaskan skema kuat meski itu artinya
# conviction selalu jatuh ke self-report.
DEEPSEEK_STRICT_TOOL_ENABLED: bool = os.getenv("DEEPSEEK_STRICT_TOOL_ENABLED", "0").lower() in ("1", "true", "yes")

_openai_client = None
_openai_beta_client = None
_last_response_metadata: ContextVar[dict | None] = ContextVar("llm_last_response_metadata", default=None)
_last_request_metadata: ContextVar[dict | None] = ContextVar("llm_last_request_metadata", default=None)


def _capture_request_metadata(kwargs: dict, *, transport: str) -> None:
    """Capture generation controls without retaining messages, tools, or secrets.

    This is deliberately the physical adapter seam: tests can prove the value
    handed to the SDK rather than merely checking a logical treatment config.
    """
    extra_body = kwargs.get("extra_body") or {}
    thinking = (extra_body.get("thinking") or {}).get("type")
    response_format = kwargs.get("response_format") or {}
    _last_request_metadata.set({
        "provider": provider_identity(),
        "transport_protocol": "openai_compatible" if LLM_PROVIDER == "openai" else "ollama",
        "transport_endpoint": transport,
        "model": kwargs.get("model"),
        "thinking_type": thinking,
        "reasoning_effort": kwargs.get("reasoning_effort"),
        "max_tokens": kwargs.get("max_tokens", kwargs.get("max_completion_tokens")),
        "token_parameter": (
            "max_tokens" if "max_tokens" in kwargs else
            "max_completion_tokens" if "max_completion_tokens" in kwargs else None
        ),
        "temperature": kwargs.get("temperature"),
        "top_p": kwargs.get("top_p"),
        "response_format": response_format.get("type") if isinstance(response_format, dict) else response_format,
        "stream": bool(kwargs.get("stream")),
        "tools_enabled": bool(kwargs.get("tools")),
        "tool_choice_enabled": bool(kwargs.get("tool_choice")),
    })


def _capture_response_metadata(resp, requested_model: str) -> None:
    """Thread-safe provider provenance consumed by the runtime policy seam."""
    usage = getattr(resp, "usage", None)
    details = getattr(usage, "completion_tokens_details", None)
    reasoning = getattr(usage, "reasoning_tokens", None)
    if reasoning is None and details is not None:
        reasoning = getattr(details, "reasoning_tokens", None)
    cache_hit = getattr(usage, "prompt_cache_hit_tokens", None)
    if cache_hit is None:
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        cache_hit = getattr(prompt_details, "cached_tokens", None) if prompt_details else None
    choices = getattr(resp, "choices", None) or []
    choice = choices[0] if choices else None
    message = getattr(choice, "message", None) if choice is not None else None
    visible_content = getattr(message, "content", None) or ""
    if not visible_content and message is not None:
        tool_calls = getattr(message, "tool_calls", None) or []
        if tool_calls:
            visible_content = getattr(getattr(tool_calls[0], "function", None), "arguments", None) or ""
    _last_response_metadata.set({
        # ``LLM_PROVIDER=openai`` describes the wire protocol.  DeepSeek is the
        # vendor receiving the request and must remain the audit/treatment
        # identity even though its SDK surface is OpenAI-compatible.
        "provider": provider_identity(),
        "transport_protocol": "openai_compatible" if LLM_PROVIDER == "openai" else "ollama",
        "requested_model": requested_model,
        "response_model": getattr(resp, "model", None),
        "system_fingerprint": getattr(resp, "system_fingerprint", None),
        # Chat-completion objects are returned by the SDK only for a successful
        # HTTP completion; DeepSeek's compatible endpoint uses 200 for this
        # response.  Raw-response callers may attach the exact status directly.
        "http_status": getattr(resp, "http_status", None) or (200 if LLM_PROVIDER == "openai" else None),
        "prompt_tokens": getattr(usage, "prompt_tokens", None),
        "completion_tokens": getattr(usage, "completion_tokens", None),
        "reasoning_tokens": reasoning,
        "cache_hit_tokens": cache_hit,
        "cache_miss_tokens": getattr(usage, "prompt_cache_miss_tokens", None),
        "finish_reason": getattr(choice, "finish_reason", None) if choice is not None else None,
        "visible_content_chars": len(visible_content),
        "visible_content_bytes": len(visible_content.encode("utf-8")),
    })


def get_last_response_metadata() -> dict:
    """Return a copy so callers cannot mutate another call's telemetry."""
    return dict(_last_response_metadata.get() or {})


def get_last_request_metadata() -> dict:
    """Return sanitized parameters supplied to the most recent SDK request."""
    return dict(_last_request_metadata.get() or {})


def restore_call_metadata(response: dict | None, request: dict | None) -> None:
    """Transfer provider provenance from a bounded worker to its caller."""
    _last_response_metadata.set(dict(response or {}))
    _last_request_metadata.set(dict(request or {}))


def _get_openai_client():
    global _openai_client
    if _openai_client is None:
        from openai import OpenAI
        _openai_client = OpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL, max_retries=0)
        logger.info(f"OpenAI client initialized (model default: {OPENAI_MODEL})")
    return _openai_client


def _get_openai_beta_client():
    """Client terpisah untuk endpoint /beta DeepSeek — satu-satunya jalur yang
    dukung strict function-calling (jaminan schema setara json_schema strict
    OpenAI). TIDAK dipakai untuk call biasa — endpoint beta scope-nya sempit,
    salah pakai bisa nolak param yang endpoint utama terima."""
    global _openai_beta_client
    if _openai_beta_client is None:
        from openai import OpenAI
        _base = (OPENAI_BASE_URL or "").rstrip("/") + "/beta"
        _openai_beta_client = OpenAI(api_key=OPENAI_API_KEY, base_url=_base, max_retries=0)
        logger.info(f"OpenAI beta client initialized (strict tool-calling, base={_base})")
    return _openai_beta_client


def _schema_to_strict_tool(schema: dict, name: str) -> dict:
    """JSON schema → definisi tool untuk strict function-calling DeepSeek. Dipaksa
    dipanggil via tool_choice (bukan dibiarkan opsional) — kita cuma butuh output
    terstruktur, bukan agentic tool-use beneran."""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": f"Return the {name} result as structured arguments.",
            "strict": True,
            "parameters": schema,
        },
    }


def _schema_example(schema: dict, _depth: int = 0) -> object:
    """Contoh nilai minimal yang valid dari JSON schema — dipakai membangun hint
    teks untuk dialek DeepSeek (json_object mode, tak baca schema formal).
    _depth guard cegah rekursi pada struktur schema yang aneh."""
    if _depth > 6:
        return None
    if "enum" in schema:
        return schema["enum"][0]
    t = schema.get("type", "string")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), t[0] if t else "string")
    if t == "object":
        return {k: _schema_example(v, _depth + 1) for k, v in schema.get("properties", {}).items()}
    if t == "array":
        return [_schema_example(schema.get("items", {"type": "string"}), _depth + 1)]
    if t in ("number", "integer"):
        return 0
    if t == "boolean":
        return False
    if t == "null":
        return None
    return "..."


def _schema_field_lines(schema: dict, prefix: str = "") -> list[str]:
    """Deskripsi field wajib/tipe/enum, flat — teks pengganti schema formal untuk
    dialek DeepSeek. Schema tetap SATU sumber kebenaran (dipakai jalur OpenAI asli
    via json_schema strict); di sini diturunkan otomatis jadi teks, bukan
    didokumentasikan ulang manual per prompt (drift-proof by construction)."""
    lines = []
    props = schema.get("properties", {})
    required = set(schema.get("required", props.keys()))
    for k, v in props.items():
        t = v.get("type", "any")
        if "enum" in v:
            desc = f"salah satu dari {v['enum']}"
        elif t == "array":
            item_t = v.get("items", {}).get("type", "object")
            desc = f"array of {item_t}"
        elif t == "object":
            desc = "object (lihat sub-field di bawahnya)"
        else:
            desc = str(t)
        mark = "wajib" if k in required else "opsional"
        lines.append(f"{prefix}- {k}: {desc} ({mark})")
        if v.get("type") == "object":
            lines += _schema_field_lines(v, prefix + "  ")
        if v.get("type") == "array" and v.get("items", {}).get("type") == "object":
            lines += _schema_field_lines(v["items"], prefix + "  ")
    return lines


def _inject_json_mode_hint(messages: list[dict], schema: dict) -> list[dict]:
    """DeepSeek json_object mode MENSYARATKAN kata 'json' di prompt + contoh format
    (dokumentasi resmi) — tanpa ini API bisa balas non-JSON atau kosong. Disisipkan
    ke pesan TERAKHIR (selalu giliran user berisi data match, di keempat call site).
    Return list BARU — tidak memutasi `messages` milik caller (dipakai lagi setelah
    call, mis. messages.append({"role":"assistant",...}) di Turn 1)."""
    example = json.dumps(_schema_example(schema), ensure_ascii=False)
    field_lines = "\n".join(_schema_field_lines(schema))
    hint = (
        "\n\n--- FORMAT JSON (WAJIB) ---\n"
        "Balas HANYA dengan satu objek json valid, tanpa markdown/teks lain di luar objek itu.\n"
        f"Field:\n{field_lines}\n"
        f"Contoh BENTUK (nilai contoh, BUKAN isi sebenarnya):\n{example}"
    )
    new_messages = list(messages)
    last = dict(new_messages[-1])
    last["content"] = (last.get("content") or "") + hint
    new_messages[-1] = last
    return new_messages


def _log_usage(model: str, usage) -> None:
    """Log token usage + cache hit/miss — TANPA ini kita nggak bisa jawab "DeepSeek
    dimaksimalkan atau belum" karena caching (57× lebih murah per token saat hit)
    jalan OTOMATIS di sisi server tapi invisible di sini kalau tak dibaca dari
    `usage`. DeepSeek expose `prompt_cache_hit_tokens`/`prompt_cache_miss_tokens`;
    OpenAI expose `prompt_tokens_details.cached_tokens` — getattr defensif karena
    bentuknya beda per vendor dan field ini absen total di Ollama."""
    if usage is None:
        return
    cache_hit = getattr(usage, "prompt_cache_hit_tokens", None)
    cache_miss = getattr(usage, "prompt_cache_miss_tokens", None)
    if cache_hit is None:
        _details = getattr(usage, "prompt_tokens_details", None)
        cache_hit = getattr(_details, "cached_tokens", None) if _details else None
    logger.info(
        f"[usage] model={model} prompt={getattr(usage, 'prompt_tokens', None)} "
        f"completion={getattr(usage, 'completion_tokens', None)} "
        f"cache_hit={cache_hit} cache_miss={cache_miss}"
    )


def _deepseek_thinking_on(allow_thinking: bool) -> bool:
    """Thinking EFEKTIF = master switch DAN call-site yang memang layak membayarnya.

    Dua lapis, bukan satu, karena kesalahan nyata 2026-08-05: `DEEPSEEK_THINKING_ENABLED`
    dulu berlaku GLOBAL, sehingga menyalakannya untuk Turn 1 diam-diam ikut menyalakan
    `ai_analysis_service` — panel naratif user-facing jadi ~11 detik (dari ~3 detik) dan
    completion-nya 1.409 token, padahal panel itu cuma MENJELASKAN prediksi yang sudah
    jadi, bukan mengambil keputusan. Tak ada yang menyadarinya sampai log produksi dibaca.

    `allow_thinking` default **False** di semua entry point → call site BARU tak akan
    pernah diam-diam membayar reasoning; menyalakannya harus eksplisit di tempat yang
    memang mengambil keputusan (Turn 1 & single-shot fallback). Master switch tetap jadi
    rollback satu baris untuk seluruh sistem.
    """
    return bool(DEEPSEEK_THINKING_ENABLED and allow_thinking)


def _deepseek_thinking_extra_body_and_budget(
    num_predict: int | None, *, allow_thinking: bool,
) -> "tuple[dict, int | None]":
    """extra_body thinking + budget token efektif — SATU tempat dipakai chat_stream
    & chat_structured_logprobs supaya keputusan nyala/tidak konsisten di kedua jalur
    (dulu risiko drift kalau ditulis dua kali)."""
    _on = _deepseek_thinking_on(allow_thinking)
    mode = "enabled" if _on else "disabled"
    budget = num_predict
    if budget is not None and _on:
        budget = budget + DEEPSEEK_THINKING_TOKEN_HEADROOM
    return {"thinking": {"type": mode}}, budget


# Panjang trace <think>…</think> DeepSeek TAK TERDUGA — headroom tetap (walau
# besar) kadang masih kurang, terverifikasi empiris 2026-08-05: match yg sama,
# reasoning_effort berbeda ("low"/"high" vs "medium") bisa hasilkan finish_reason
# beda (stop vs length) di prompt IDENTIK. Jadi budget statis TAK BISA menjamin
# selesai — satu-satunya sinyal PASTI "kehabisan token di tengah mikir" adalah
# `finish_reason == "length"` (BUKAN JSONDecodeError generik, yang cuma gejala
# hilir). _DEEPSEEK_TRUNCATION_MAX_RETRIES kali eskalasi ×_DEEPSEEK_TRUNCATION_ESCALATION
# sebelum menyerah ke fallback existing (legacy streaming/single-shot).
#
# MAX_RETRIES 2 → 1 (2026-08-07, bersama headroom 20000). Menaikkan budget dasar juga
# menaikkan PLAFON eskalasi, dan plafon itu tak pernah diverifikasi: dgn 2 retry ia
# jadi 20.600 → 51.500 → **128.750**, sementara satu-satunya nilai yang TERBUKTI
# diterima API adalah 21.500. Kalau cap max-output model di bawah plafon itu, retry
# terakhir kena HTTP 400 — yaitu KEGAGALAN KERAS di jalur yang seharusnya jaring
# pengaman. Dgn 1 retry plafonnya 51.500 saja. Ongkosnya ~nol: retry #2 hanya
# tercapai bila trace melewati 51.500 token, sementara max observed 13.571 — jadi
# yang dibuang adalah cabang yang tak pernah dieksekusi TAPI bisa gagal keras.
# Naikkan kembali ke 2 hanya bila truncation di 20.600 benar-benar teramati.
_DEEPSEEK_TRUNCATION_MAX_RETRIES = int(os.getenv("DEEPSEEK_TRUNCATION_MAX_RETRIES", "1"))
_DEEPSEEK_TRUNCATION_ESCALATION = float(os.getenv("DEEPSEEK_TRUNCATION_ESCALATION", "2.5"))


def _call_with_truncation_retry(create_fn, oai_kwargs: dict, tok_param: str, budget: int | None):
    """create_fn(**oai_kwargs) → resp, retry dgn budget dieskalasi kalau
    finish_reason=='length'. `budget=None` skips truncation retries. Empty
    structured responses get one retry at the unchanged token cap; every
    physical request still consumes the shared deadline/attempt budget."""
    from backend.core.prediction_llm_budget import provider_request_timeout
    def request():
        remaining = provider_request_timeout()
        kwargs = dict(oai_kwargs)
        if remaining is not None:
            kwargs["timeout"] = remaining
        return create_fn(**kwargs)

    resp = request()
    choice = (getattr(resp, "choices", None) or [None])[0]
    message = getattr(choice, "message", None)
    if (oai_kwargs.get("response_format") and message is not None
            and getattr(choice, "finish_reason", None) == "stop"
            and not (getattr(message, "content", None) or "").strip()
            and not getattr(message, "tool_calls", None)):
        # A completed reasoning-only answer is not structured output. Retry
        # once with unchanged generation settings and the remaining budget.
        _log_usage(oai_kwargs.get("model", "unknown"), getattr(resp, "usage", None))
        reserve_nested_provider_attempt()
        resp = request()
    if budget is None:
        return resp
    attempt = 0
    while (attempt < _DEEPSEEK_TRUNCATION_MAX_RETRIES
           and getattr(resp.choices[0], "finish_reason", None) == "length"):
        attempt += 1
        budget = int(budget * _DEEPSEEK_TRUNCATION_ESCALATION)
        oai_kwargs[tok_param] = budget
        logger.warning(
            f"[DeepSeek-thinking] truncated (finish_reason=length) → retry #{attempt}/"
            f"{_DEEPSEEK_TRUNCATION_MAX_RETRIES}, budget={budget}"
        )
        # The outer logical attempt was already admitted by runtime policy;
        # each hidden truncation retry is a new physical provider request and
        # must consume the same prediction-global budget.
        reserve_nested_provider_attempt()
        resp = request()
    return resp


def resolve_model(model: str | None) -> str:
    """Pilih model sesuai provider. Kalau caller pass model Ollama (mis. 'qwen3.5:4b')
    tapi provider=openai, override ke OPENAI_MODEL."""
    if LLM_PROVIDER == "openai":
        if not model or ":" in (model or "") or model in ("mistral", "qwen3.5:4b"):
            return OPENAI_MODEL
        return model
    return model or "qwen3.5:4b"


def chat_stream(model: str, messages: list[dict], options: dict | None = None,
                think: bool = False, response_format: str | None = None,
                json_schema: dict | None = None,
                allow_thinking: bool = False) -> Iterator[str]:
    """Stream chat completion sebagai token string. Provider-agnostic.

    `allow_thinking` (dialek DeepSeek): default **False** — call site harus MEMINTA
    reasoning secara eksplisit. Lihat `_deepseek_thinking_on` untuk alasannya (thinking
    global pernah diam-diam membebani panel AI user-facing). `think` yang lain di atas
    adalah parameter Ollama, tak berhubungan.

    options keys (Ollama-style) akan di-map:
      - temperature, top_p → passthrough ke OpenAI
      - num_predict → max_tokens
      - num_ctx → ignored pada OpenAI

    response_format:
      - "json"  → force valid JSON output (OpenAI: json_object mode; Ollama: format=json)
      - None    → free-form text
    json_schema:
      - dict    → structured output yang DIJAMIN sesuai schema (OpenAI: json_schema strict;
                  Ollama: format=<schema>). Override response_format. Bikin JSON-repair
                  di sisi caller tak perlu (output valid + struktur terjamin).
    """
    options = options or {}
    messages = sanitize_provider_payload(messages)
    model = resolve_model(model)

    if LLM_PROVIDER == "openai":
        client = _get_openai_client()
        # Reasoning models (o1/o3/o4) don't support temperature/top_p + use max_completion_tokens
        # (prefix OpenAI asli saja — nama DeepSeek deepseek-v4-* tak pernah match, dan itu benar:
        # dialek DeepSeek ditangani lewat _DEEPSEEK_DIALECT, bukan lewat daftar ini.)
        _is_reasoning = model.startswith(("o1", "o3", "o4"))
        _messages = messages
        if json_schema is not None and _DEEPSEEK_DIALECT and not _is_reasoning:
            _messages = _inject_json_mode_hint(messages, json_schema)
        oai_kwargs = {
            "model": model,
            "messages": _messages,
            "stream": True,
            # Tanpa ini, chunk terakhir stream (choices=[] , usage terisi) tak pernah
            # bawa data usage — didukung OpenAI asli & DeepSeek keduanya, aman universal.
            "stream_options": {"include_usage": True},
        }
        if _DEEPSEEK_DIALECT:
            # `thinking` bukan param OpenAI standar → lewat extra_body (escape hatch
            # resmi openai-python). Nyala hanya bila master switch DAN allow_thinking.
            oai_kwargs["extra_body"], _ = _deepseek_thinking_extra_body_and_budget(
                None, allow_thinking=allow_thinking)
        _tok_param = "max_tokens" if _DEEPSEEK_DIALECT else "max_completion_tokens"
        _retry_budget = None  # None → non-streaming+retry di bawah TAK aktif (thinking OFF/OpenAI asli)
        if not _is_reasoning:
            if "temperature" in options:
                oai_kwargs["temperature"] = options["temperature"]
            if "top_p" in options:
                oai_kwargs["top_p"] = options["top_p"]
            if "num_predict" in options:
                # `max_completion_tokens` (OpenAI asli) vs `max_tokens` (DeepSeek) — TIAP
                # arah salah gagal 400. gpt-5.4-mini MENOLAK `max_tokens`; DeepSeek MENOLAK
                # `max_completion_tokens` (dok resmi, per 2026-08). Unconditional per dialek
                # base_url, bukan model-sniffing — lihat _DEEPSEEK_DIALECT.
                _budget = options["num_predict"]
                if _DEEPSEEK_DIALECT:
                    _, _budget = _deepseek_thinking_extra_body_and_budget(
                        _budget, allow_thinking=allow_thinking)
                    if _deepseek_thinking_on(allow_thinking) and json_schema is not None:
                        _retry_budget = _budget
                oai_kwargs[_tok_param] = _budget
        else:
            # reasoning models: map num_predict → max_completion_tokens (3x buffer for reasoning tokens)
            if "num_predict" in options:
                oai_kwargs["max_completion_tokens"] = options["num_predict"] * 3
        if not _is_reasoning:
            # Reasoning models don't support response_format cleanly
            if json_schema is not None:
                if _DEEPSEEK_DIALECT:
                    # Tak ada json_schema strict di DeepSeek — hint teks disisipkan di
                    # _messages di atas; struktur di sini hanya json_object.
                    oai_kwargs["response_format"] = {"type": "json_object"}
                else:
                    oai_kwargs["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {"name": "football_prediction", "strict": True, "schema": json_schema},
                    }
            elif response_format == "json":
                oai_kwargs["response_format"] = {"type": "json_object"}

        if _retry_budget is not None:
            # Thinking ON + json_schema: panjang trace <think>…</think> tak terduga
            # (terverifikasi empiris 2026-08-05 — 2/4 match structured GAGAL karena
            # kehabisan budget di tengah mikir). Retry-on-truncation (finish_reason
            # == "length") cuma bisa dicek di respons UTUH, jadi jalur ini SENGAJA
            # non-streaming (bukan konsumsi token-per-token) — aman krn semua caller
            # chat_stream+json_schema (single-shot fallback, ai_analysis,
            # context_brief) sudah "".join(...) hasilnya, tak pernah proses token
            # live. Kontrak Iterator[str] dipertahankan: hasil di-yield sekali di akhir.
            oai_kwargs["stream"] = False
            oai_kwargs.pop("stream_options", None)
            resp = _call_with_truncation_retry(client.chat.completions.create, oai_kwargs, _tok_param, _retry_budget)
            _log_usage(model, getattr(resp, "usage", None))
            _capture_response_metadata(resp, model)
            content = resp.choices[0].message.content or ""
            if content:
                yield content
            return

        stream = client.chat.completions.create(**oai_kwargs)
        for chunk in stream:
            _usage = getattr(chunk, "usage", None)
            if _usage is not None:
                # Chunk usage-only (choices=[]) — HARUS dibaca di sini sebelum
                # early-continue di bawah, kalau tidak akan terlewat selamanya.
                _log_usage(model, _usage)
                _capture_response_metadata(chunk, model)
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            tok = getattr(delta, "content", None)
            if tok:
                yield tok
        return

    # Default: Ollama
    ollama_kwargs = dict(
        model=model,
        messages=messages,
        think=think,
        stream=True,
        options=options,
    )
    if json_schema is not None:
        # Ollama structured output: format menerima JSON schema dict langsung
        ollama_kwargs["format"] = json_schema
    elif response_format == "json":
        ollama_kwargs["format"] = "json"
    for _chunk in _ollama_client.chat(**ollama_kwargs):
        yield _chunk["message"]["content"]


def _structured_logprobs_deepseek_strict_tool(
    model: str, messages: list[dict], options: dict,
    json_schema: dict, schema_name: str, want_logprobs: bool, top_logprobs: int,
    allow_thinking: bool = False,
    physical_max_tokens: int | None = None,
) -> "tuple[str, list | None]":
    """Strict function-calling via endpoint /beta DeepSeek — jaminan schema setara
    json_schema strict OpenAI (BUKAN json_object+hint yang cuma andalan prompt).
    CAVEAT terverifikasi empiris (2026-08-04): `logprobs` balik KOSONG saat
    dikombinasikan dgn tool_choice yang dipaksa (beda dari json_object di endpoint
    biasa) — caller (chat_structured_logprobs) yang memutuskan kapan trade-off ini
    layak diambil, lihat DEEPSEEK_STRICT_TOOL_ENABLED. Dipanggil HANYA dari
    chat_structured_logprobs, yang WAJIB bungkus try/except dan fallback ke
    json_object bila ini gagal — endpoint beta belum tentu stabil (mis. tak
    reachable di region tertentu), jadi fungsi ini boleh raise apa saja, caller
    yang menentukan nasibnya."""
    client = _get_openai_beta_client()
    tool = _schema_to_strict_tool(json_schema, schema_name)
    oai_kwargs: dict = {
        "model": model,
        "messages": messages,  # TANPA hint — schema sendiri yang menjamin struktur
        "stream": False,
        "tools": [tool],
        "tool_choice": {"type": "function", "function": {"name": schema_name}},
    }
    oai_kwargs["extra_body"], _budget = _deepseek_thinking_extra_body_and_budget(
        options.get("num_predict"), allow_thinking=allow_thinking)
    if physical_max_tokens is not None:
        _budget = min(_budget, physical_max_tokens) if _budget is not None else physical_max_tokens
    if "temperature" in options:
        oai_kwargs["temperature"] = options["temperature"]
    if "top_p" in options:
        oai_kwargs["top_p"] = options["top_p"]
    if _budget is not None:
        oai_kwargs["max_tokens"] = _budget
    if want_logprobs:
        oai_kwargs["logprobs"] = True
        oai_kwargs["top_logprobs"] = min(top_logprobs, 5)
    _capture_request_metadata(oai_kwargs, transport="deepseek_beta_tool")
    resp = _call_with_truncation_retry(client.chat.completions.create, oai_kwargs, "max_tokens",
                                      None if physical_max_tokens is not None else _budget)
    _log_usage(model, getattr(resp, "usage", None))
    _capture_response_metadata(resp, model)
    choice = resp.choices[0]
    tool_calls = getattr(choice.message, "tool_calls", None) or []
    if not tool_calls:
        raise ValueError("strict tool-calling: model tak memanggil tool (tool_calls kosong)")
    content = tool_calls[0].function.arguments or ""
    lp = choice.logprobs.content if (getattr(choice, "logprobs", None) and choice.logprobs) else None
    return content, lp


def chat_structured_logprobs(
    model: str,
    messages: list[dict],
    options: dict | None = None,
    json_schema: dict | None = None,
    schema_name: str = "turn1_verdict",
    want_logprobs: bool = True,
    top_logprobs: int = 5,
    allow_thinking: bool = False,
    allow_strict_tool: bool = True,
    physical_max_tokens: int | None = None,
) -> "tuple[str, list | None]":
    """Non-streaming structured call. Return (content_str, logprobs_content|None).

    logprobs_content = response.choices[0].logprobs.content (list token objects,
    tiap objek punya .token + .top_logprobs) — HANYA di OpenAI non-reasoning.
    None di Ollama (tak ada logprobs) / reasoning models / bila API menolak.

    Dipakai Turn-1 ReAct: satu call = structured output (schema strict) SEKALIGUS
    distribusi token pick (conviction empiris) — tanpa call kedua.

    `allow_thinking` default False — lihat `_deepseek_thinking_on`.
    `physical_max_tokens` caps the total including reasoning and disables
    truncation escalation for callers with a bounded latency contract.
    """
    if physical_max_tokens is not None and (
        not isinstance(physical_max_tokens, int) or isinstance(physical_max_tokens, bool) or physical_max_tokens <= 0
    ):
        raise ValueError('INVALID_PHYSICAL_TOKEN_CAP')
    options = options or {}
    messages = sanitize_provider_payload(messages)
    model = resolve_model(model)

    if LLM_PROVIDER == "openai":
        _is_reasoning = model.startswith(("o1", "o3", "o4"))
        if _is_reasoning:
            # Caller seharusnya gating pre-call (legacy path) — defensive only.
            raise ValueError("reasoning model: logprobs/response_format unsupported — pakai jalur legacy")

        # Strict tool-calling dipakai bila: (a) caller tak minta logprobs sama sekali
        # (free win, nol trade-off), atau (b) DEEPSEEK_STRICT_TOOL_ENABLED eksplisit
        # nyala (skema kuat DIPRIORITASKAN meski conviction jatuh ke self-report).
        # Default (want_logprobs=True + toggle off) TETAP json_object+hint — lihat
        # catatan DEEPSEEK_STRICT_TOOL_ENABLED di atas.
        #
        # Guard thinking: DeepSeek MENOLAK kombinasi thinking + tool_choice yang
        # dipaksa dengan HTTP 400 ("Thinking mode does not support this tool_choice")
        # — terverifikasi 2026-08-05, kena di SETIAP panggilan. Fallback di bawah
        # menanganinya dengan benar, tapi round-trip-nya terbuang percuma ke error yang
        # sudah pasti. Dua fitur ini mutually exclusive di sisi DeepSeek, jadi dipilih
        # di sini alih-alih ditabrakkan dulu. Dievaluasi per-call (`allow_thinking`),
        # bukan dari master switch saja: call site yang TIDAK meminta thinking tetap
        # berhak memakai strict-tool walau master switch nyala.
        if (allow_strict_tool and json_schema is not None and _DEEPSEEK_DIALECT
                and not _deepseek_thinking_on(allow_thinking)
                and (not want_logprobs or DEEPSEEK_STRICT_TOOL_ENABLED)):
            try:
                return _structured_logprobs_deepseek_strict_tool(
                    model, messages, options, json_schema, schema_name, want_logprobs,
                    top_logprobs, allow_thinking=allow_thinking, physical_max_tokens=physical_max_tokens)
            except Exception as e:
                # Endpoint /beta belum tentu stabil untuk semua kombinasi (mis. /beta
                # sendiri tak reachable di region tertentu) — turun ke json_object+hint
                # di bawah, BUKAN gagal total. Fallback INTERNAL (tak terlihat caller)
                # — beda dari fallback Turn1→legacy-streaming yang terlihat di tag [t1:...].
                logger.warning(
                    f"[chat_structured_logprobs] strict tool-calling (beta) gagal ({e}) "
                    f"→ fallback json_object+hint"
                )
                reserve_nested_provider_attempt()

        client = _get_openai_client()
        _messages = messages
        if json_schema is not None and _DEEPSEEK_DIALECT:
            _messages = _inject_json_mode_hint(messages, json_schema)
        oai_kwargs: dict = {
            "model": model,
            "messages": _messages,
            "stream": False,
        }
        if _DEEPSEEK_DIALECT:
            # Sama persis dgn chat_stream, satu helper. Lihat `_deepseek_thinking_on`.
            oai_kwargs["extra_body"], _ = _deepseek_thinking_extra_body_and_budget(
                None, allow_thinking=allow_thinking)
        if "temperature" in options:
            oai_kwargs["temperature"] = options["temperature"]
        if "top_p" in options:
            oai_kwargs["top_p"] = options["top_p"]
        _tok_param = "max_tokens" if _DEEPSEEK_DIALECT else "max_completion_tokens"
        _budget = None  # None → _call_with_truncation_retry skip (retry cuma relevan saat thinking ON)
        if "num_predict" in options:
            # lihat catatan di chat_stream — arah param BENAR tergantung dialek base_url.
            _budget = options["num_predict"]
            if _DEEPSEEK_DIALECT:
                _, _budget = _deepseek_thinking_extra_body_and_budget(
                    _budget, allow_thinking=allow_thinking)
                oai_kwargs[_tok_param] = _budget
                if not _deepseek_thinking_on(allow_thinking):
                    _budget = None  # thinking OFF → budget statis 600-2000 selama ini reliable, tak perlu retry-guard
            else:
                oai_kwargs[_tok_param] = _budget
        if physical_max_tokens is not None:
            oai_kwargs[_tok_param] = min(oai_kwargs.get(_tok_param, physical_max_tokens), physical_max_tokens)
            # A physical ceiling includes thinking tokens and cannot grow on
            # truncation. The caller observes an incomplete answer explicitly.
            _budget = None
        if json_schema is not None:
            if _DEEPSEEK_DIALECT:
                oai_kwargs["response_format"] = {"type": "json_object"}
            else:
                oai_kwargs["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": schema_name, "strict": True, "schema": json_schema},
                }
        if want_logprobs:
            oai_kwargs["logprobs"] = True
            # Clamp ke 5: gpt-5.4-mini menolak >5 ("must be less than or equal to 5"),
            # gpt-4o-mini menerima 8, DeepSeek menerima 0-20 (dok resmi) — 5 aman di
            # SEMUA dialek yang terpakai sejauh ini. Tanpa clamp, retry-tanpa-logprobs
            # di bawah akan menelan error itu dan conviction diam-diam turun ke
            # self-report — arm ke-switch tanpa jejak. 5 kandidat cukup:
            # _logprob_pick_dist hanya meng-agregasi 3 kelas (Home/Draw/Away) via
            # prefix-match.
            oai_kwargs["top_logprobs"] = min(top_logprobs, 5)
        _capture_request_metadata(oai_kwargs, transport="openai_compatible_chat_completions")
        try:
            resp = _call_with_truncation_retry(client.chat.completions.create, oai_kwargs, _tok_param, _budget)
        except Exception as e:
            # Proxy/model non-OpenAI bisa menolak kombinasi logprobs+json_schema →
            # retry SEKALI tanpa logprobs (structured tetap jalan; conviction fallback
            # self-report di caller). Error lain biarkan naik (caller fallback legacy).
            if want_logprobs and "logprob" in str(e).lower():
                logger.warning(f"[chat_structured_logprobs] logprobs ditolak API ({e}) → retry tanpa logprobs")
                oai_kwargs.pop("logprobs", None)
                oai_kwargs.pop("top_logprobs", None)
                reserve_nested_provider_attempt()
                resp = _call_with_truncation_retry(client.chat.completions.create, oai_kwargs, _tok_param, _budget)
            else:
                raise
        _log_usage(model, getattr(resp, "usage", None))
        _capture_response_metadata(resp, model)
        choice = resp.choices[0]
        content = choice.message.content or ""
        lp = choice.logprobs.content if (getattr(choice, "logprobs", None) and choice.logprobs) else None
        return content, lp

    # Ollama: structured via format=schema, tanpa logprobs.
    ollama_kwargs = dict(
        model=model,
        messages=messages,
        think=False,
        stream=False,
        options=options,
    )
    if json_schema is not None:
        ollama_kwargs["format"] = json_schema
    resp = _ollama_client.chat(**ollama_kwargs)
    return resp["message"]["content"], None
