"""
LLM provider abstraction — switch between Ollama (lokal) dan OpenAI API via env var.

Set LLM_PROVIDER=openai untuk pakai OpenAI, LLM_PROVIDER=ollama (default) untuk lokal.
Call site pakai chat_stream(model, messages, options) → Iterator[str] (yield token).
"""

import os
import logging
from typing import Iterator

from .config import _ollama_client

logger = logging.getLogger(__name__)

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "ollama").lower()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL") or None

_openai_client = None


def _get_openai_client():
    global _openai_client
    if _openai_client is None:
        from openai import OpenAI
        _openai_client = OpenAI(api_key=OPENAI_API_KEY, base_url=OPENAI_BASE_URL)
        logger.info(f"OpenAI client initialized (model default: {OPENAI_MODEL})")
    return _openai_client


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
                json_schema: dict | None = None) -> Iterator[str]:
    """Stream chat completion sebagai token string. Provider-agnostic.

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
    model = resolve_model(model)

    if LLM_PROVIDER == "openai":
        client = _get_openai_client()
        # Reasoning models (o1/o3/o4) don't support temperature/top_p + use max_completion_tokens
        _is_reasoning = model.startswith(("o1", "o3", "o4"))
        oai_kwargs = {
            "model": model,
            "messages": messages,
            "stream": True,
        }
        if not _is_reasoning:
            if "temperature" in options:
                oai_kwargs["temperature"] = options["temperature"]
            if "top_p" in options:
                oai_kwargs["top_p"] = options["top_p"]
            if "num_predict" in options:
                # `max_completion_tokens`, BUKAN `max_tokens`: model generasi baru
                # (mis. gpt-5.4-mini) MENOLAK `max_tokens` dengan HTTP 400
                # ("Unsupported parameter"), sementara model lama (gpt-4o-mini)
                # menerima KEDUANYA — terverifikasi probe 2026-08-01. Jadi ini
                # unconditional, bukan model-sniffing: daftar nama model yang harus
                # diingat manusia adalah kelas bug yang sama dengan _XGA_LEAGUES.
                oai_kwargs["max_completion_tokens"] = options["num_predict"]
        else:
            # reasoning models: map num_predict → max_completion_tokens (3x buffer for reasoning tokens)
            if "num_predict" in options:
                oai_kwargs["max_completion_tokens"] = options["num_predict"] * 3
        if not _is_reasoning:
            # Reasoning models don't support response_format cleanly
            if json_schema is not None:
                oai_kwargs["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "football_prediction", "strict": True, "schema": json_schema},
                }
            elif response_format == "json":
                oai_kwargs["response_format"] = {"type": "json_object"}

        stream = client.chat.completions.create(**oai_kwargs)
        for chunk in stream:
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


def chat_structured_logprobs(
    model: str,
    messages: list[dict],
    options: dict | None = None,
    json_schema: dict | None = None,
    schema_name: str = "turn1_verdict",
    want_logprobs: bool = True,
    top_logprobs: int = 5,
) -> "tuple[str, list | None]":
    """Non-streaming structured call. Return (content_str, logprobs_content|None).

    logprobs_content = response.choices[0].logprobs.content (list token objects,
    tiap objek punya .token + .top_logprobs) — HANYA di OpenAI non-reasoning.
    None di Ollama (tak ada logprobs) / reasoning models / bila API menolak.

    Dipakai Turn-1 ReAct: satu call = structured output (schema strict) SEKALIGUS
    distribusi token pick (conviction empiris) — tanpa call kedua.
    """
    options = options or {}
    model = resolve_model(model)

    if LLM_PROVIDER == "openai":
        _is_reasoning = model.startswith(("o1", "o3", "o4"))
        if _is_reasoning:
            # Caller seharusnya gating pre-call (legacy path) — defensive only.
            raise ValueError("reasoning model: logprobs/response_format unsupported — pakai jalur legacy")
        client = _get_openai_client()
        oai_kwargs: dict = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if "temperature" in options:
            oai_kwargs["temperature"] = options["temperature"]
        if "top_p" in options:
            oai_kwargs["top_p"] = options["top_p"]
        if "num_predict" in options:
            # lihat catatan di chat_stream — `max_tokens` ditolak model generasi baru.
            oai_kwargs["max_completion_tokens"] = options["num_predict"]
        if json_schema is not None:
            oai_kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": json_schema},
            }
        if want_logprobs:
            oai_kwargs["logprobs"] = True
            # Clamp ke 5: gpt-5.4-mini menolak >5 ("must be less than or equal to 5"),
            # gpt-4o-mini menerima 8. Tanpa clamp, retry-tanpa-logprobs di bawah akan
            # menelan error itu dan conviction diam-diam turun ke self-report — arm
            # ke-switch tanpa jejak. 5 kandidat cukup: _logprob_pick_dist hanya
            # meng-agregasi 3 kelas (Home/Draw/Away) via prefix-match.
            oai_kwargs["top_logprobs"] = min(top_logprobs, 5)
        try:
            resp = client.chat.completions.create(**oai_kwargs)
        except Exception as e:
            # Proxy/model non-OpenAI bisa menolak kombinasi logprobs+json_schema →
            # retry SEKALI tanpa logprobs (structured tetap jalan; conviction fallback
            # self-report di caller). Error lain biarkan naik (caller fallback legacy).
            if want_logprobs and "logprob" in str(e).lower():
                logger.warning(f"[chat_structured_logprobs] logprobs ditolak API ({e}) → retry tanpa logprobs")
                oai_kwargs.pop("logprobs", None)
                oai_kwargs.pop("top_logprobs", None)
                resp = client.chat.completions.create(**oai_kwargs)
            else:
                raise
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
