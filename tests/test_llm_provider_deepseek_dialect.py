"""Dialek DeepSeek di backend/core/llm_provider.py — request-shaping tanpa network.

Kenapa ini ada: DeepSeek adalah backend OpenAI-compatible tapi dua hal API-nya beda
dari OpenAI asli dan gagal SENYAP kalau salah arah — endpoint menerima kwargs yang
salah 400, atau (untuk json_schema→json_object) balas non-JSON tanpa exception yang
jelas:
  1. param panjang output: `max_tokens` (DeepSeek) vs `max_completion_tokens` (OpenAI
     generasi baru, mis. gpt-5.4-mini) — arah salah di KEDUA sisi sudah pernah terjadi
     (lihat cutover gpt-5.4-mini 2026-08-01).
  2. `response_format`: DeepSeek tak punya json_schema strict, hanya json_object +
     hint teks yang disisipkan otomatis dari schema yang sama (_inject_json_mode_hint).

Suite ini pakai fake OpenAI client (tangkap kwargs, no real network) supaya salah
arah di salah satu dari dua hal itu ketahuan tanpa API key.
"""
import json
import sys
import os
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.core import llm_provider as lp


# ─── Fake OpenAI client — tangkap kwargs, tak ada network ──────────────────────

class _FakeMessage:
    def __init__(self, content):
        self.content = content


class _FakeChoice:
    def __init__(self, content, finish_reason="stop"):
        self.message = _FakeMessage(content)
        self.logprobs = None
        self.finish_reason = finish_reason


class _FakeResponse:
    def __init__(self, content='{"ok": true}', finish_reason="stop"):
        self.choices = [_FakeChoice(content, finish_reason)]
        self.usage = None


class _FakeStream:
    def __iter__(self):
        return iter([])  # kwargs sudah tertangkap; isi chunk tak relevan di suite ini


class _FakeCompletions:
    def __init__(self, capture):
        self._capture = capture

    def create(self, **kwargs):
        self._capture.append(kwargs)
        return _FakeStream() if kwargs.get("stream") else _FakeResponse()


class _FakeChat:
    def __init__(self, capture):
        self.completions = _FakeCompletions(capture)


class _FakeClient:
    def __init__(self, capture):
        self.chat = _FakeChat(capture)


# ─── Fake client khusus strict tool-calling (endpoint /beta) ───────────────────

class _FakeFunctionCall:
    def __init__(self, arguments):
        self.arguments = arguments


class _FakeToolCall:
    def __init__(self, arguments):
        self.function = _FakeFunctionCall(arguments)


class _FakeToolMessage:
    def __init__(self, tool_calls):
        self.content = None
        self.tool_calls = tool_calls


class _FakeToolChoice:
    def __init__(self, tool_calls):
        self.message = _FakeToolMessage(tool_calls)
        self.logprobs = None


class _FakeToolResponse:
    def __init__(self, arguments='{"pick": "Home", "confidence": 0.7, "notes": []}'):
        self.choices = [_FakeToolChoice([_FakeToolCall(arguments)])]


class _FakeToolCompletions:
    def __init__(self, capture, arguments=None):
        self._capture = capture
        self._arguments = arguments

    def create(self, **kwargs):
        self._capture.append(kwargs)
        return _FakeToolResponse(**({"arguments": self._arguments} if self._arguments else {}))


class _FakeToolClient:
    """Client sukses strict tool-calling — tool_calls terisi valid."""
    def __init__(self, capture, arguments=None):
        self.chat = type("_C", (), {"completions": _FakeToolCompletions(capture, arguments)})()


def _raising_beta_client():
    raise RuntimeError("beta endpoint tak tersedia di test (simulasi)")


_SCHEMA = {
    "type": "object",
    "properties": {
        "pick": {"type": "string", "enum": ["Home", "Away"]},
        "confidence": {"type": "number"},
        "notes": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["pick", "confidence", "notes"],
    "additionalProperties": False,
}

_MESSAGES = [
    {"role": "system", "content": "system prompt"},
    {"role": "user", "content": "data match di sini"},
]


def _patch_openai(monkeypatch, deepseek: bool):
    """Default: beta client (strict tool-calling) di-patch supaya RAISE — jalur
    chat_structured_logprobs otomatis fallback ke json_object, dan `capture[0]`
    tetap kwargs json_object seperti sebelum strict tool-calling ada (kompat semua
    test lama tanpa perlu diubah). Test yang KHUSUS menguji jalur strict pakai
    _patch_openai_beta_ok, bukan fixture ini.

    DEEPSEEK_THINKING_ENABLED dipaksa False di sini (independen dari default modul,
    yang defaultnya TRUE sejak 2026-08-05) — test di fixture ini menguji hal LAIN
    (max_tokens vs max_completion_tokens, json_object+hint, dst), bukan thinking;
    test yang KHUSUS menguji thinking meng-override eksplisit sendiri."""
    capture = []
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", deepseek)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", False)
    monkeypatch.setattr(lp, "_get_openai_client", lambda: _FakeClient(capture))
    monkeypatch.setattr(lp, "_get_openai_beta_client", _raising_beta_client)
    return capture


def _patch_openai_beta_ok(monkeypatch, arguments=None):
    """Beta client (strict tool-calling) SUKSES — dipakai test yang menguji jalur
    strict itu sendiri, bukan fallback-nya."""
    capture = []
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", False)
    monkeypatch.setattr(lp, "_get_openai_beta_client", lambda: _FakeToolClient(capture, arguments))
    return capture


# ─── chat_stream: token-param & response_format per dialek ─────────────────────

def test_chat_stream_deepseek_uses_max_tokens_not_max_completion_tokens(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=True)
    list(lp.chat_stream(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"temperature": 0.1, "num_predict": 600},
        json_schema=_SCHEMA,
    ))
    kwargs = capture[0]
    assert "max_tokens" in kwargs, kwargs
    assert "max_completion_tokens" not in kwargs, kwargs
    assert kwargs["max_tokens"] == 600


def test_chat_stream_deepseek_disables_thinking_by_default(monkeypatch):
    """V4 reasoning ON by default menghabiskan budget token sebelum sempat
    menjawab (terverifikasi empiris match 23567, 2026-08-04 — content kosong di
    ketiga arm). Guard ini mengunci extra_body={"thinking":{"type":"disabled"}}
    supaya regresi diam-diam (mis. refactor yang menghapusnya) langsung ketahuan
    di sini, bukan lewat gejala "empty content" di produksi lagi."""
    capture = _patch_openai(monkeypatch, deepseek=True)
    list(lp.chat_stream(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA,
    ))
    assert capture[0]["extra_body"] == {"thinking": {"type": "disabled"}}


def test_chat_stream_openai_does_not_send_thinking_extra_body(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=False)
    list(lp.chat_stream(
        model="gpt-5.4-mini", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA,
    ))
    assert "extra_body" not in capture[0]


def test_chat_stream_openai_uses_max_completion_tokens(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=False)
    list(lp.chat_stream(
        model="gpt-5.4-mini", messages=_MESSAGES,
        options={"temperature": 0.1, "num_predict": 600},
        json_schema=_SCHEMA,
    ))
    kwargs = capture[0]
    assert "max_completion_tokens" in kwargs, kwargs
    assert "max_tokens" not in kwargs, kwargs
    assert kwargs["max_completion_tokens"] == 600


def test_chat_stream_deepseek_json_schema_becomes_json_object_plus_hint(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=True)
    original_last_content = _MESSAGES[-1]["content"]
    list(lp.chat_stream(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA,
    ))
    kwargs = capture[0]
    assert kwargs["response_format"] == {"type": "json_object"}
    sent_last = kwargs["messages"][-1]["content"]
    assert "json" in sent_last.lower()  # syarat dokumentasi resmi DeepSeek
    assert "pick" in sent_last and "confidence" in sent_last and "notes" in sent_last
    # caller's original list/dict tak boleh termutasi (dipakai lagi di caller, mis. Turn 1)
    assert _MESSAGES[-1]["content"] == original_last_content


def test_chat_stream_openai_json_schema_stays_strict(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=False)
    list(lp.chat_stream(
        model="gpt-5.4-mini", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA,
    ))
    kwargs = capture[0]
    assert kwargs["response_format"]["type"] == "json_schema"
    assert kwargs["response_format"]["json_schema"]["strict"] is True
    assert kwargs["response_format"]["json_schema"]["schema"] == _SCHEMA
    # tak ada hint disisipkan di jalur OpenAI asli — pesan user apa adanya
    assert kwargs["messages"][-1]["content"] == _MESSAGES[-1]["content"]


# ─── chat_structured_logprobs: sama, plus logprobs clamp tak berubah ───────────

def test_structured_logprobs_deepseek_dialect(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=True)
    lp.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA,
        want_logprobs=True, top_logprobs=20,
    )
    kwargs = capture[0]
    assert "max_tokens" in kwargs and "max_completion_tokens" not in kwargs
    assert kwargs["response_format"] == {"type": "json_object"}
    assert "json" in kwargs["messages"][-1]["content"].lower()
    assert kwargs["extra_body"] == {"thinking": {"type": "disabled"}}
    # DeepSeek terima top_logprobs 0-20, tapi clamp ke 5 tetap berlaku (agregasi
    # 3-kelas cukup 5 kandidat) — bukan hal yang boleh diam-diam berubah per dialek.
    assert kwargs["top_logprobs"] == 5


def test_structured_logprobs_openai_dialect_unaffected(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=False)
    lp.chat_structured_logprobs(
        model="gpt-5.4-mini", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA,
        want_logprobs=True,
    )
    kwargs = capture[0]
    assert "max_completion_tokens" in kwargs and "max_tokens" not in kwargs
    assert kwargs["response_format"]["type"] == "json_schema"


def test_deepseek_metadata_uses_vendor_identity_not_transport_name(monkeypatch):
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", True)
    response = SimpleNamespace(
        model="deepseek-v4-flash", system_fingerprint="fp-live",
        usage=SimpleNamespace(
            prompt_tokens=10, completion_tokens=5, reasoning_tokens=3,
            prompt_cache_hit_tokens=2, prompt_cache_miss_tokens=8,
            completion_tokens_details=None, prompt_tokens_details=None,
        ),
        http_status=200,
    )
    lp._capture_response_metadata(response, "deepseek-v4-flash")
    metadata = lp.get_last_response_metadata()
    assert metadata["provider"] == "deepseek"
    assert metadata["transport_protocol"] == "openai_compatible"
    assert metadata["response_model"] == "deepseek-v4-flash"
    assert metadata["system_fingerprint"] == "fp-live"
    assert metadata["http_status"] == 200


def test_deepseek_nested_reasoning_usage_maps_without_double_counting(monkeypatch):
    """DeepSeek exposes reasoning as a breakdown of completion tokens.

    The normalized fields retain both the inclusive completion total and its
    reasoning subset.  Consumers must not add them together.
    """
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", True)
    response = SimpleNamespace(
        model="deepseek-v4-flash", system_fingerprint="fp-live",
        usage=SimpleNamespace(
            prompt_tokens=2902, completion_tokens=5785, reasoning_tokens=None,
            prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=2902,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=5282),
            prompt_tokens_details=None,
        ),
        http_status=200,
    )
    lp._capture_response_metadata(response, "deepseek-v4-flash")
    metadata = lp.get_last_response_metadata()
    assert metadata["completion_tokens"] == 5785
    assert metadata["reasoning_tokens"] == 5282
    assert metadata["completion_tokens"] - metadata["reasoning_tokens"] == 503


def test_production_context_cap_reaches_physical_deepseek_http_body_with_thinking_headroom(monkeypatch):
    """Capture the JSON body after openai-python serializes ``extra_body``.

    The production-context caller labels 350 as ``num_predict``, but it is not
    an enforceable visible-answer cap once thinking is enabled.  The frozen V2
    adapter deliberately sends an inclusive physical cap of 350 + 20,000
    reasoning headroom.  This test prevents future reports from incorrectly
    calling 350 the HTTP cap.
    """
    import httpx
    from openai import OpenAI

    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, request=request, json={
            "id": "audit-response",
            "object": "chat.completion",
            "created": 0,
            "model": "deepseek-v4-flash",
            "system_fingerprint": "fp-audit",
            "choices": [{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": '{"ok":true}', "reasoning_content": "hidden"},
                "logprobs": None,
            }],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 6,
                "total_tokens": 16,
                "prompt_cache_hit_tokens": 0,
                "prompt_cache_miss_tokens": 10,
                "completion_tokens_details": {"reasoning_tokens": 2},
            },
        })

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = OpenAI(
        api_key="test-not-a-credential",
        base_url="https://api.deepseek.com",
        http_client=http_client,
    )
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_TOKEN_HEADROOM", 20_000)
    monkeypatch.setattr(lp, "_get_openai_client", lambda: client)

    lp.chat_structured_logprobs(
        model="deepseek-v4-flash",
        messages=_MESSAGES,
        options={"temperature": 0.1, "top_p": 0.9, "num_predict": 350, "num_ctx": 2048},
        json_schema={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        },
        want_logprobs=False,
        allow_thinking=True,
    )

    assert len(bodies) == 1
    body = bodies[0]
    assert body["model"] == "deepseek-v4-flash"
    assert body["thinking"] == {"type": "enabled"}
    assert body["max_tokens"] == 20_350
    assert body["response_format"] == {"type": "json_object"}
    assert body["stream"] is False
    assert "reasoning_effort" not in body
    assert "tools" not in body and "tool_choice" not in body
    assert "num_ctx" not in body


# ─── Strict tool-calling (endpoint /beta) — jaminan schema, bukan cuma hint ────

def test_structured_logprobs_deepseek_uses_strict_tool_when_beta_available(monkeypatch):
    capture = _patch_openai_beta_ok(monkeypatch)
    content, _ = lp.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA,
        schema_name="turn1_verdict", want_logprobs=False,
    )
    kwargs = capture[0]
    assert kwargs["tools"] == [lp._schema_to_strict_tool(_SCHEMA, "turn1_verdict")]
    assert kwargs["tool_choice"] == {"type": "function", "function": {"name": "turn1_verdict"}}
    assert "response_format" not in kwargs  # strict tool-calling gantikan response_format
    # TANPA hint disisipkan — schema (via tool) sendiri yang menjamin struktur
    assert kwargs["messages"][-1]["content"] == _MESSAGES[-1]["content"]
    assert content == '{"pick": "Home", "confidence": 0.7, "notes": []}'


def test_structured_logprobs_deepseek_strict_tool_falls_back_on_error(monkeypatch):
    """Beta endpoint gagal (network/param ditolak) → fallback OTOMATIS ke
    json_object+hint, TAK PERNAH raise ke caller Turn 1 karena ini semata-mata
    strategi internal — caller (llm_service.py) hanya lihat hasil chat_structured_logprobs
    sukses atau tidak, bukan arm mana yang dipakai di dalamnya."""
    capture = _patch_openai(monkeypatch, deepseek=True)  # beta client di-patch RAISE
    content, _ = lp.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA, want_logprobs=False,
    )
    kwargs = capture[0]
    assert kwargs["response_format"] == {"type": "json_object"}  # fallback json_object
    assert "tools" not in kwargs
    assert content == '{"ok": true}'  # dari _FakeResponse (jalur fallback)


def test_structured_logprobs_deepseek_strict_tool_empty_tool_calls_falls_back(monkeypatch):
    """Model dipaksa tool_choice tapi entah kenapa tak memanggil tool (tool_calls
    kosong) — HARUS diperlakukan sama seperti error lain, bukan lolos dgn content
    kosong (itu persis kelas bug 'empty content' yang menutup migrasi awal)."""
    beta_capture = []

    class _EmptyToolCompletions:
        def create(self, **kwargs):
            beta_capture.append(kwargs)
            return _EmptyResponse()

    class _EmptyResponse:
        def __init__(self):
            self.choices = [_FakeToolChoice([])]  # tool_calls kosong

    class _EmptyToolClient:
        def __init__(self):
            self.chat = type("_C", (), {"completions": _EmptyToolCompletions()})()

    fallback_capture = []
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", True)
    # Thinking WAJIB off di sini: jalur strict-tool memang dimatikan saat thinking ON
    # (DeepSeek menolak kombinasinya, HTTP 400). Yang diuji di sini adalah fallback
    # saat tool_calls KOSONG, jadi prasyaratnya strict-tool harus benar-benar jalan.
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", False)
    monkeypatch.setattr(lp, "_get_openai_beta_client", lambda: _EmptyToolClient())
    monkeypatch.setattr(lp, "_get_openai_client", lambda: _FakeClient(fallback_capture))

    content, _ = lp.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA, want_logprobs=False,
    )
    assert len(beta_capture) == 1  # strict tool DICOBA
    assert fallback_capture, "harus jatuh ke fallback json_object, bukan content kosong"
    assert fallback_capture[0]["response_format"] == {"type": "json_object"}


def test_strict_tool_skipped_when_logprobs_wanted_and_toggle_off(monkeypatch):
    """want_logprobs=True (mayoritas produksi, Turn 1 default) + toggle OFF (default)
    → strict tool TAK PERNAH dicoba sama sekali (bukan dicoba-lalu-fallback) — beta
    client tak boleh sampai ke-invoke, karena strict tool balikin logprobs KOSONG
    (verified live 2026-08-04) dan itu meregresi conviction empiris tanpa toggle
    eksplisit dari siapa pun."""
    beta_invoked = []
    fallback_capture = []
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", True)
    monkeypatch.setattr(lp, "DEEPSEEK_STRICT_TOOL_ENABLED", False)
    monkeypatch.setattr(lp, "_get_openai_beta_client", lambda: beta_invoked.append(1) or _raising_beta_client())
    monkeypatch.setattr(lp, "_get_openai_client", lambda: _FakeClient(fallback_capture))
    lp.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA, want_logprobs=True,
    )
    assert beta_invoked == [], "beta client tak boleh dipanggil sama sekali di path ini"
    assert fallback_capture and fallback_capture[0]["response_format"] == {"type": "json_object"}


def test_strict_tool_used_when_logprobs_wanted_but_toggle_on(monkeypatch):
    """Toggle eksplisit ON → strict tool DIPRIORITASKAN meski want_logprobs=True
    (trade-off diambil sadar, bukan default)."""
    capture = _patch_openai_beta_ok(monkeypatch)
    monkeypatch.setattr(lp, "DEEPSEEK_STRICT_TOOL_ENABLED", True)
    lp.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA, want_logprobs=True,
    )
    assert capture and "tools" in capture[0]


def test_strict_tool_skipped_when_thinking_enabled(monkeypatch):
    """DeepSeek MENOLAK thinking + tool_choice dipaksa (HTTP 400 "Thinking mode does
    not support this tool_choice", terverifikasi live 2026-08-05, kena di SETIAP
    panggilan). Fallback menanganinya, tapi round-trip-nya terbuang ke error yang
    sudah pasti — jadi beta client tak boleh disentuh sama sekali saat thinking ON."""
    beta_invoked = []
    fallback_capture = []
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", True)
    monkeypatch.setattr(lp, "DEEPSEEK_STRICT_TOOL_ENABLED", True)  # sengaja ON
    monkeypatch.setattr(lp, "_get_openai_beta_client",
                        lambda: beta_invoked.append(1) or _raising_beta_client())
    monkeypatch.setattr(lp, "_get_openai_client", lambda: _FakeClient(fallback_capture))

    lp.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA, want_logprobs=False,
        allow_thinking=True,
    )
    assert beta_invoked == [], "beta client tak boleh dipanggil saat thinking ON"
    assert fallback_capture[0]["response_format"] == {"type": "json_object"}
    assert fallback_capture[0]["extra_body"] == {"thinking": {"type": "enabled"}}


def test_strict_tool_still_used_when_thinking_disabled(monkeypatch):
    """Kontrol diskriminatif: guard di atas tak boleh mematikan strict-tool secara
    umum — dengan thinking OFF, jalur strict tetap dipakai seperti sebelumnya."""
    capture = _patch_openai_beta_ok(monkeypatch)   # sudah set THINKING_ENABLED=False
    lp.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA, want_logprobs=False,
    )
    assert capture and "tools" in capture[0]


def test_schema_to_strict_tool_shape():
    tool = lp._schema_to_strict_tool(_SCHEMA, "turn1_verdict")
    assert tool["type"] == "function"
    assert tool["function"]["name"] == "turn1_verdict"
    assert tool["function"]["strict"] is True
    assert tool["function"]["parameters"] == _SCHEMA


# ─── Retry-on-truncation (finish_reason=="length") — akar penyebab kegagalan
# thinking mode terverifikasi live 2026-08-05 (2/4 match structured GAGAL karena
# kehabisan budget di tengah <think>…</think>) ──────────────────────────────────

def test_truncation_retry_escalates_budget_until_success(monkeypatch):
    """Menguji MEKANISME eskalasi (×2,5 tiap retry) lintas beberapa langkah, jadi ia
    meng-override `_DEEPSEEK_TRUNCATION_MAX_RETRIES` secara EKSPLISIT — default
    produksi kini 1 (lihat llm_provider.py), dan test yang ikut berubah makna saat
    default di-flip adalah test yang tak bisa dipercaya."""
    monkeypatch.setattr(lp, "_DEEPSEEK_TRUNCATION_MAX_RETRIES", 2)
    calls = []

    def _create_fn(**kwargs):
        calls.append(kwargs.get("max_tokens"))
        # truncated 2x, sukses di percobaan ke-3
        finish = "length" if len(calls) < 3 else "stop"
        return _FakeResponse(content='{"pick":"Home"}', finish_reason=finish)

    oai_kwargs = {"max_tokens": 1000}
    resp = lp._call_with_truncation_retry(_create_fn, oai_kwargs, "max_tokens", 1000)
    assert resp.choices[0].finish_reason == "stop"
    assert calls == [1000, 2500, 6250]  # eskalasi ×2.5 tiap retry (default)
    assert oai_kwargs["max_tokens"] == 6250  # kwargs ikut ter-update (dipakai retry-tanpa-logprobs)


def test_truncation_retry_gives_up_after_max_retries(monkeypatch):
    monkeypatch.setattr(lp, "_DEEPSEEK_TRUNCATION_MAX_RETRIES", 2)
    calls = []

    def _create_fn(**kwargs):
        calls.append(kwargs.get("max_tokens"))
        return _FakeResponse(finish_reason="length")  # SELALU truncated

    resp = lp._call_with_truncation_retry(_create_fn, {"max_tokens": 1000}, "max_tokens", 1000)
    assert len(calls) == 3  # 1 percobaan awal + 2 retry, lalu MENYERAH (bukan infinite loop)
    assert resp.choices[0].finish_reason == "length"  # caller (chat_structured_logprobs dst) yg tangani


def test_truncation_retry_skipped_when_budget_none():
    """budget=None (thinking OFF, atau caller tanpa num_predict) → jalur pintas,
    finish_reason tak pernah dicek — cost nol utk kasus yg tak pernah butuh ini."""
    calls = []

    def _create_fn(**kwargs):
        calls.append(1)
        return _FakeResponse(finish_reason="length")  # walau truncated, TAK di-retry

    resp = lp._call_with_truncation_retry(_create_fn, {}, "max_tokens", None)
    assert len(calls) == 1
    assert resp.choices[0].finish_reason == "length"


def test_structured_logprobs_retries_on_truncation_when_thinking_enabled(monkeypatch):
    """Integrasi: chat_structured_logprobs (jalur json_object, want_logprobs=True
    → strict tool TAK dicoba) benar2 retry saat thinking ON dan call pertama
    truncated."""
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_TOKEN_HEADROOM", 3000)
    monkeypatch.setattr(lp, "_get_openai_beta_client", _raising_beta_client)

    capture = []

    def _create_fn(**kwargs):
        capture.append(kwargs)
        finish = "length" if len(capture) == 1 else "stop"
        return _FakeResponse(content='{"pick":"Home","confidence":0.7,"notes":[]}', finish_reason=finish)

    monkeypatch.setattr(lp, "_get_openai_client", lambda: type("_C", (), {
        "chat": type("_H", (), {"completions": type("_D", (), {"create": staticmethod(_create_fn)})()})()
    })())

    content, _ = lp.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA, want_logprobs=True,
        allow_thinking=True,
    )
    assert len(capture) == 2  # 1 gagal (truncated) + 1 retry sukses
    assert capture[0]["max_tokens"] == 600 + 3000  # budget awal (num_predict+headroom)
    assert capture[1]["max_tokens"] == int((600 + 3000) * lp._DEEPSEEK_TRUNCATION_ESCALATION)
    assert content == '{"pick":"Home","confidence":0.7,"notes":[]}'


def test_physical_token_cap_prevents_thinking_headroom_and_retry_escalation(monkeypatch):
    monkeypatch.setattr(lp, 'LLM_PROVIDER', 'openai')
    monkeypatch.setattr(lp, '_DEEPSEEK_DIALECT', True)
    monkeypatch.setattr(lp, 'DEEPSEEK_THINKING_ENABLED', True)
    monkeypatch.setattr(lp, 'DEEPSEEK_THINKING_TOKEN_HEADROOM', 20000)
    calls = []
    def create(**kwargs):
        calls.append(kwargs)
        return _FakeResponse(content='', finish_reason='length')
    monkeypatch.setattr(lp, '_get_openai_client', lambda: type('Client', (), {
        'chat': type('Chat', (), {'completions': type('Completions', (), {'create': staticmethod(create)})()})()})())
    lp.chat_structured_logprobs(model='deepseek-v4-flash', messages=_MESSAGES,
        options={'num_predict':350}, json_schema=_SCHEMA, want_logprobs=False,
        allow_thinking=True, physical_max_tokens=2048)
    assert len(calls) == 1
    assert calls[0]['max_tokens'] == 2048
    assert calls[0]['extra_body']['thinking']['type'] == 'enabled'


def test_structured_logprobs_no_retry_when_thinking_disabled(monkeypatch):
    """Default (thinking OFF) — TAK ADA retry guard sama sekali, walau server
    entah kenapa lapor finish_reason=length (regresi lama tak boleh muncul lagi)."""
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", False)
    monkeypatch.setattr(lp, "_get_openai_beta_client", _raising_beta_client)

    capture = []

    def _create_fn(**kwargs):
        capture.append(kwargs)
        return _FakeResponse(content='{"ok": true}', finish_reason="length")

    monkeypatch.setattr(lp, "_get_openai_client", lambda: type("_C", (), {
        "chat": type("_H", (), {"completions": type("_D", (), {"create": staticmethod(_create_fn)})()})()
    })())

    lp.chat_structured_logprobs(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA, want_logprobs=True,
    )
    assert len(capture) == 1  # nol retry


def test_chat_stream_json_schema_retries_on_truncation_when_thinking_enabled(monkeypatch):
    """chat_stream (single-shot fallback / ai_analysis / context_brief) — sama
    persis, kontrak Iterator[str] dipertahankan (hasil di-yield sekali di akhir)."""
    monkeypatch.setattr(lp, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(lp, "_DEEPSEEK_DIALECT", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_TOKEN_HEADROOM", 3000)

    capture = []

    def _create_fn(**kwargs):
        capture.append(kwargs)
        finish = "length" if len(capture) == 1 else "stop"
        return _FakeResponse(content='{"ok": true}', finish_reason=finish)

    monkeypatch.setattr(lp, "_get_openai_client", lambda: type("_C", (), {
        "chat": type("_H", (), {"completions": type("_D", (), {"create": staticmethod(_create_fn)})()})()
    })())

    out = "".join(lp.chat_stream(
        model="deepseek-v4-flash", messages=_MESSAGES,
        options={"num_predict": 600}, json_schema=_SCHEMA, allow_thinking=True,
    ))
    assert len(capture) == 2
    assert capture[0]["stream"] is False  # non-streaming (retry butuh resp utuh)
    assert out == '{"ok": true}'


# ─── Pure helpers: contoh & deskripsi schema ────────────────────────────────────

def test_schema_example_respects_enum_and_types():
    ex = lp._schema_example(_SCHEMA)
    assert ex["pick"] == "Home"  # enum pertama, bukan tebakan generik
    assert isinstance(ex["confidence"], (int, float))
    assert isinstance(ex["notes"], list)


def test_schema_field_lines_marks_required_and_enum():
    lines = "\n".join(lp._schema_field_lines(_SCHEMA))
    assert "pick" in lines and "wajib" in lines
    assert "Home" in lines and "Away" in lines  # enum values disebut


# ─── Usage/cache observability — tanpa ini caching DeepSeek (otomatis, tapi
# invisible tanpa dibaca) tak bisa diverifikasi jalan atau tidak ───────────────

def test_chat_stream_requests_usage_via_stream_options(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=True)
    list(lp.chat_stream(model="deepseek-v4-flash", messages=_MESSAGES, options={}))
    assert capture[0]["stream_options"] == {"include_usage": True}


class _FakeUsage:
    def __init__(self, prompt_tokens=100, completion_tokens=20,
                 cache_hit=None, cache_miss=None):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        if cache_hit is not None:
            self.prompt_cache_hit_tokens = cache_hit
        if cache_miss is not None:
            self.prompt_cache_miss_tokens = cache_miss


def test_log_usage_reads_deepseek_cache_fields(caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="backend.core.llm_provider"):
        lp._log_usage("deepseek-v4-flash", _FakeUsage(cache_hit=80, cache_miss=20))
    assert any("cache_hit=80" in r.message and "cache_miss=20" in r.message
               for r in caplog.records)


def test_log_usage_handles_none_without_crash():
    lp._log_usage("deepseek-v4-flash", None)  # tak boleh raise


def test_thinking_requires_explicit_allow_per_call_site(monkeypatch):
    """Master switch ON saja TIDAK cukup — call site harus meminta eksplisit.

    Ini menutup kesalahan nyata 2026-08-05: thinking global diam-diam ikut menyalakan
    `ai_analysis_service` (panel naratif user-facing jadi ~11s dari ~3s, completion
    1.409 token) padahal panel itu cuma MENJELASKAN prediksi yang sudah jadi. Default
    False berarti call site BARU tak akan pernah diam-diam membayar reasoning."""
    capture = _patch_openai(monkeypatch, deepseek=True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", True)   # master ON
    list(lp.chat_stream(model="deepseek-v4-flash", messages=_MESSAGES,
                         options={"num_predict": 600}))          # tanpa allow_thinking
    assert capture[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert capture[0]["max_tokens"] == 600  # nol headroom → tak membayar apa pun


def test_thinking_on_only_when_master_and_allow_both_true(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_TOKEN_HEADROOM", 8000)
    list(lp.chat_stream(model="deepseek-v4-flash", messages=_MESSAGES,
                         options={"num_predict": 600}, allow_thinking=True))
    assert capture[0]["extra_body"] == {"thinking": {"type": "enabled"}}
    assert capture[0]["max_tokens"] == 8600


def test_master_switch_off_overrides_allow_thinking(monkeypatch):
    """Rollback satu baris harus mematikan SEMUA call site, termasuk yang meminta."""
    capture = _patch_openai(monkeypatch, deepseek=True)   # master OFF di fixture
    list(lp.chat_stream(model="deepseek-v4-flash", messages=_MESSAGES,
                         options={"num_predict": 600}, allow_thinking=True))
    assert capture[0]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert capture[0]["max_tokens"] == 600


def test_narrative_call_sites_do_not_request_thinking():
    """Guard anti-drift terhadap SUMBER: `ai_analysis_service` & `context_brief_service`
    adalah lapisan naratif/ekstraksi, bukan pengambil keputusan — keduanya tak boleh
    meminta thinking. Diuji di source karena inilah kesalahan yang baru saja terjadi:
    tak ada yang menyadarinya sampai log produksi dibaca."""
    import inspect
    from backend.services import ai_analysis_service, context_brief_service
    for mod in (ai_analysis_service, context_brief_service):
        assert "allow_thinking" not in inspect.getsource(mod), \
            f"{mod.__name__} tak boleh meminta thinking (lapisan naratif, bukan keputusan)"


def test_decision_call_sites_do_request_thinking():
    """Only canonical decision calls request thinking.

    The sampled consensus probe is intentionally non-thinking so its temperature
    treatment is supported by DeepSeek; it is not a production decision path.
    """
    import inspect
    from backend.services import llm_service
    source = inspect.getsource(llm_service)
    # Turn 1 and its fallbacks retain thinking. Bounded evidence assessments
    # use non-thinking structured output, verified by a request-level test.
    assert source.count("allow_thinking=True") == 3
    assert "allow_thinking=False," in source


def test_production_defaults_are_locked():
    """Default produksi dikunci di sini supaya perubahannya SENGAJA, bukan efek
    samping refactor. Ketiganya punya konsekuensi biaya/latensi/routing nyata:
      - THINKING=ON    : keputusan user 2026-08-05; latensi Turn1 5-7s → 18-60s
      - STRICT_TOOL=OFF: strict-tool mengosongkan logprobs, dan Turn 1 membutuhkannya
      - HEADROOM=20000 : 8000 → 13000 → 20000, keduanya 2026-08-07. 8.600 duduk antara
        p90 (7.846) dan p95 (8.799) trace Turn1, jadi ~6-11% panggilan kepotong dan
        attempt-nya DIBUANG UTUH (retry memanggil ulang dari nol, token hangus tetap
        ditagih). 13.600 lalu terbukti TERLALU MEPET dalam satu run: sampel 13.571 =
        29 token di bawah plafon. 20.600 dipilih karena masih di bawah 21.500 yang
        TERBUKTI diterima API — batas provider dipakai dari bukti, bukan ditebak.
      - MAX_RETRIES=1  : plafon eskalasi 20.600→51.500 (bukan →128.750). Retry #2 cuma
        tercapai bila trace >51.500 (max observed 13.571) — cabang yang tak pernah
        jalan tapi bisa gagal KERAS (HTTP 400) kalau cap model di bawahnya.
    Kalau salah satu di-flip, test ini gagal dan pembacanya dipaksa membaca alasannya
    di komentar llm_provider.py — bukan menemukan perubahannya lewat tagihan API.

    NB: sampai 2026-08-07 fungsi ini kehilangan baris `def`-nya sehingga body-nya
    menempel ke test di atasnya dan docstring ini jadi string mati — assertion-nya
    tetap jalan, tapi di bawah nama test yang salah DAN tak pernah dievaluasi kalau
    assert di atasnya lebih dulu gagal. Dipisah kembali saat menaikkan headroom."""
    import os as _os
    assert _os.getenv("DEEPSEEK_THINKING_ENABLED") is None, \
        ".env/lingkungan meng-override default kode — test ini menguji DEFAULT"
    assert _os.getenv("DEEPSEEK_THINKING_TOKEN_HEADROOM") is None, \
        ".env/lingkungan meng-override default kode — test ini menguji DEFAULT"
    assert lp.DEEPSEEK_THINKING_ENABLED is True
    assert lp.DEEPSEEK_STRICT_TOOL_ENABLED is False
    assert lp.DEEPSEEK_THINKING_TOKEN_HEADROOM == 20000
    assert lp._DEEPSEEK_TRUNCATION_MAX_RETRIES == 1
    # Plafon eskalasi = konsekuensi TURUNAN dari dua konstanta di atas, dan justru
    # itu yang berisiko (tak pernah diverifikasi ke API). Dikunci eksplisit supaya
    # menaikkan headroom tanpa memikirkan plafonnya bikin test ini memerah.
    _turn1_budget = 600 + lp.DEEPSEEK_THINKING_TOKEN_HEADROOM
    _ceiling = _turn1_budget * (lp._DEEPSEEK_TRUNCATION_ESCALATION
                                ** lp._DEEPSEEK_TRUNCATION_MAX_RETRIES)
    assert _turn1_budget == 20600
    assert _ceiling == 51500


# ─── Toggle DEEPSEEK_THINKING_ENABLED — headroom token TERPISAH (bukan pengali) ──
# Catatan: default modul kini ON (keputusan produksi 2026-08-05), tapi test-test di
# bawah meng-override eksplisit supaya menguji KEDUA arm terlepas dari default —
# test yang ikut berubah makna saat default di-flip adalah test yang tak bisa dipercaya.

def test_thinking_disabled_state_adds_no_token_headroom(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", False)
    list(lp.chat_stream(model="deepseek-v4-flash", messages=_MESSAGES,
                         options={"num_predict": 600}))
    kwargs = capture[0]
    assert kwargs["extra_body"] == {"thinking": {"type": "disabled"}}
    assert kwargs["max_tokens"] == 600  # tak ada headroom ditambahkan


def test_thinking_enabled_adds_separate_headroom_not_multiplier(monkeypatch):
    capture = _patch_openai(monkeypatch, deepseek=True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_TOKEN_HEADROOM", 3000)
    list(lp.chat_stream(model="deepseek-v4-flash", messages=_MESSAGES,
                         options={"num_predict": 600}, allow_thinking=True))
    kwargs = capture[0]
    assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}}
    # ADITIF (600+3000), bukan pengali (600*3000) — budget jawaban asli tak boleh
    # ikut membengkak/menyusut proporsional terhadap headroom reasoning.
    assert kwargs["max_tokens"] == 3600


def test_thinking_toggle_consistent_between_stream_and_structured_logprobs(monkeypatch):
    """Dua fungsi, satu helper (_deepseek_thinking_extra_body_and_budget) — kalau
    ditulis dua kali manual, salah satu bisa lupa ikut ke-toggle (drift).

    NOTE: DEEPSEEK_THINKING_ENABLED=True di-set SETELAH _patch_openai (bukan
    sebelum) — fixture itu memaksa False agar test lain independen dari default
    modul; override harus urut belakangan supaya tak tertimpa balik."""
    cap_stream = _patch_openai(monkeypatch, deepseek=True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_TOKEN_HEADROOM", 3000)
    list(lp.chat_stream(model="deepseek-v4-flash", messages=_MESSAGES,
                         options={"num_predict": 600}, allow_thinking=True))

    cap_structured = _patch_openai(monkeypatch, deepseek=True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_ENABLED", True)
    monkeypatch.setattr(lp, "DEEPSEEK_THINKING_TOKEN_HEADROOM", 3000)
    lp.chat_structured_logprobs(model="deepseek-v4-flash", messages=_MESSAGES,
                                 options={"num_predict": 600}, want_logprobs=False,
                                 allow_thinking=True)

    assert cap_stream[0]["max_tokens"] == cap_structured[0]["max_tokens"] == 3600
    assert cap_stream[0]["extra_body"] == cap_structured[0]["extra_body"] == {"thinking": {"type": "enabled"}}


def test_inject_json_mode_hint_is_pure_no_mutation():
    msgs = [{"role": "user", "content": "halo"}]
    out = lp._inject_json_mode_hint(msgs, _SCHEMA)
    assert msgs[0]["content"] == "halo"  # input asli tak berubah
    assert out[0]["content"] != "halo"
    assert out is not msgs
    assert "json" in out[0]["content"].lower()
