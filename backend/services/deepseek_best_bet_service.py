"""DeepSeek Best Bet selection over already validated economic candidates."""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

SELECTION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "selected_candidate_id": {"type": ["string", "null"]},
        "no_bet": {"type": "boolean"},
        "reasoning": {"type": "string"},
        "risk_summary": {"type": "string"},
    },
    "required": ["selected_candidate_id", "no_bet", "reasoning", "risk_summary"],
}


class NoBetAbstention(ValueError):
    """No-bet yang DISENGAJA — kontraknya utuh, memang tak ada yang layak dipasang.

    Dipisahkan dari kegagalan selektor yang sesungguhnya supaya pemanggil bisa
    mencatat abstain sebagai abstain. Sebelum 2026-08-17 keduanya melempar
    `ValueError` polos dan pemanggil mencatat SEMUANYA di level ERROR dengan
    kalimat "failed closed", yang terbaca seperti malfungsi provider — padahal
    saat tak ada kandidat, provider bahkan tidak pernah dihubungi.

    Tetap turunan `ValueError` supaya pemanggil lama yang menangkapnya lewat
    `except Exception`/`except ValueError` tak berubah perilakunya.
    """

    def __init__(self, reason: str, message: str | None = None):
        self.reason = reason
        super().__init__(message or reason)


def _executable_odds(row: dict):
    """Harga yang benar-benar bisa dieksekusi: `entry_odds`, jatuh ke `odds`.

    Bentuk lama `row.get("entry_odds", row.get("odds"))` SALAH: `dict.get`
    memakai nilai default hanya bila kunci TIDAK ADA. Baris kandidat ekonomi
    selalu MENYERTAKAN `entry_odds`, kadang bernilai `None` — sehingga fallback
    ke `odds` tak pernah terjadi dan kandidat ber-harga sah ikut terbuang tanpa
    jejak. Terukur di match 46440: `entry_odds=None` sementara `odds=1.311`.

    Kelas kesalahan yang sama dengan `h2h["home_odds"]` vs `h2h["home"]` dan
    `"market_type"` vs `"market"` yang sudah tercatat di CLAUDE.md: kunci ada,
    isinya kosong, dan guard-nya menyangka kuncinya tak ada.
    """
    entry = row.get("entry_odds")
    return entry if entry is not None else row.get("odds")


def executable_candidates(diagnostic: dict | None) -> list[dict]:
    """Return only candidates that can be executed at the frozen quote."""
    return [
        copy.deepcopy(row)
        for row in (diagnostic or {}).get("candidates") or []
        if row.get("eligible") is True
        and row.get("economics_status") == "AVAILABLE"
        and row.get("market_candidate_id")
        and _executable_odds(row) is not None
    ]


def settlement_risk_summary(candidate: dict) -> str | None:
    """Describe only outcomes with positive modeled probability."""
    contract = candidate.get('settlement_contract') or {}
    probabilities = contract.get('probabilities') or []
    labels = ('full win', 'half win', 'push', 'half loss', 'full loss')
    if len(probabilities) == 2:
        labels = ('full win', 'full loss')
    elif len(probabilities) != 5:
        return None
    possible = [label for label, probability in zip(labels, probabilities)
                if isinstance(probability, (int, float)) and probability > 0]
    return 'Possible settlements: ' + ', '.join(possible) + '.' if possible else None


def _publish(result: dict, candidate: dict, response: dict) -> dict:
    market_result = result.get(candidate["market"]) or {}
    result["best_bet"] = {
        "market": candidate["market"],
        "selection": candidate["selection"],
        "confidence": market_result.get("confidence"),
        "edge": market_result.get("edge"),
        "model_probability": candidate.get("model_probability"),
        "implied_probability": candidate.get("implied_probability"),
        "expected_value": candidate.get("expected_value"),
        "robust_expected_value": candidate.get("robust_expected_value"),
        "fair_odds": candidate.get("fair_odds"),
        "entry_odds": _executable_odds(candidate),
        "quote_source": candidate.get("quote_source"),
        "quote_observed_at": candidate.get("quote_observed_at"),
        "market_candidate_id": candidate["market_candidate_id"],
        "economics_status": "AVAILABLE",
        "best_bet_eligible": True,
        "selector_arm": "deepseek",
        "reasoning": response.get("reasoning") or "DeepSeek selected an executable economic candidate.",
        "deepseek_risk_summary": response.get("risk_summary") or "",
    }
    result["deepseek_best_bet"] = {
        "selector": "deepseek",
        "selected_candidate_id": candidate["market_candidate_id"],
        "validated": True,
        "reasoning": response.get("reasoning") or "",
        "risk_summary": response.get("risk_summary") or "",
    }
    if candidate.get('policy_version'):
        result['best_bet'].update({
            'policy_version':candidate['policy_version'], 'line':candidate.get('line'),
            'confidence':candidate.get('confidence'), 'confidence_source':candidate.get('confidence_source'),
            'net_expected_value':candidate.get('net_expected_value'),
            # Keep the analysis reference comparison separate from unit-stake
            # EV calculated from the frozen execution quote and settlement.
            'reference_edge_pp':candidate.get('reference_edge_pp'),
            'reference_edge_source':candidate.get('reference_edge_source'),
            'execution_quote_odds':candidate.get('execution_quote_odds'),
            'execution_expected_value':candidate.get('execution_expected_value'),
            'execution_net_expected_value':candidate.get('execution_net_expected_value'),
            'deepseek_risk_summary':settlement_risk_summary(candidate) or result['best_bet']['deepseek_risk_summary'],
            # Confidence belongs to the matching card, not the quote economics.
            'edge':None, 'price_edge':candidate.get('price_edge'),
            'settlement_contract':copy.deepcopy(candidate.get('settlement_contract')),
            'preference_advisories':list(candidate.get('preference_advisories') or []),
            'independent_contract':True,
        })
        result['deepseek_best_bet']['risk_summary'] = result['best_bet']['deepseek_risk_summary']
    result['best_bet_suppressed'] = None
    return candidate


def select_validated_candidate(
    result: dict,
    diagnostic: dict,
    *,
    chooser: Callable[[list[dict]], dict],
) -> dict:
    """Apply a DeepSeek choice and fail closed unless it names an eligible row."""
    candidates = executable_candidates(diagnostic)
    if not candidates:
        result["best_bet"] = None
        result["deepseek_best_bet"] = {
            "selector": "deepseek", "validated": False,
            "reason": "NO_EXECUTABLE_CANDIDATE",
        }
        raise NoBetAbstention("NO_EXECUTABLE_CANDIDATE", "no executable candidate available")

    response = chooser(candidates) or {}
    if response.get("no_bet"):
        result["best_bet"] = None
        result["deepseek_best_bet"] = {
            "selector": "deepseek", "validated": False,
            "reason": "DEEPSEEK_NO_BET", "response": response,
        }
        raise NoBetAbstention("DEEPSEEK_NO_BET", "deepseek declined every candidate")

    selected_id = response.get("selected_candidate_id")
    candidate = next((row for row in candidates if row["market_candidate_id"] == selected_id), None)
    if candidate is None:
        result["best_bet"] = None
        result["deepseek_best_bet"] = {
            "selector": "deepseek", "validated": False,
            "reason": "INVALID_SELECTED_CANDIDATE", "response": response,
        }
        raise ValueError("selected candidate is not an eligible executable candidate")

    if candidate.get('policy_version'):
        from backend.services.best_bet_aggressive_service import displayed_contract_allowed
        if candidate['market'] in set(result.get('bb_excluded_markets') or ()):
            fail_closed(result, 'BEST_BET_EXCLUDED_FOR_MATCH')
            raise ValueError('selected market is excluded from Best Bet for this match')
        if not displayed_contract_allowed(result, candidate):
            fail_closed(result, 'OUTSIDE_DISPLAYED_MARKETS')
            raise ValueError('selected contract differs from the displayed market or is gated')
    return _publish(result, candidate, response)


def build_selection_messages(home_team: str, away_team: str, candidates: list[dict]) -> list[dict]:
    compact = [
        {
            "candidate_id": row["market_candidate_id"],
            "market": row["market"],
            "selection": row["selection"],
            "odds": _executable_odds(row),
            "model_probability": row.get("model_probability"),
            "fair_odds": row.get("fair_odds"),
            "expected_value": row.get("expected_value"),
            "robust_expected_value": row.get("robust_expected_value"),
            "confidence": row.get("confidence"),
            "net_expected_value": row.get('net_expected_value'),
            "preference_advisories": row.get('preference_advisories'),
            "settlement_contract": row.get('settlement_contract') if row.get('policy_version') else None,
        }
        for row in candidates
    ]
    return [
        {
            "role": "system",
            "content": (
                "You are the final Best Bet selector. Choose exactly one candidate_id "
                "from the supplied executable candidates, or choose no_bet. Do not "
                "invent markets, odds, probabilities, or candidate IDs. "
                "Candidates are a subset of the six displayed market predictions. "
                "Never change their side or line, and never select a gated NO BET prediction. Return JSON only."
                + (" The active policy is aggressive positive-net-EV selection. All supplied candidates "
                   "passed execution and positive-net-EV validation. Prefer choosing the strongest candidate. "
                   "Robust EV and legacy preference warnings inform ranking, not automatic exclusion. "
                   "For Asian contracts model_probability means full win only; half wins, pushes "
                   "and half losses are already included in expected_value and net_expected_value. "
                   "Describe only settlement outcomes with positive probability in the candidate contract. "
                   "Abstain only for a concrete unresolved issue and state that issue. "
                   "Do not invent evidence or claim a coverage target proves accuracy."
                   if any(c.get('policy_version') == 'displayed_markets_net_ev_v3' for c in candidates) else '')
            ),
        },
        {
            "role": "user",
            "content": json.dumps({
                "match": f"{home_team} vs {away_team}",
                "candidates": compact,
                "output": {
                    "selected_candidate_id": "candidate_id or null",
                    "no_bet": "boolean",
                    "reasoning": "short reason",
                    "risk_summary": "short risk summary",
                },
            }, ensure_ascii=False),
        },
    ]


def choose_with_deepseek(
    result: dict,
    diagnostic: dict,
    *,
    home_team: str,
    away_team: str,
    model: str,
    budget=None,
) -> dict:
    """Call DeepSeek and publish only a validated executable selection."""
    from backend.core.llm_provider import chat_structured_logprobs
    from backend.core.llm_runtime_policy import execute_canonical

    candidates = executable_candidates(diagnostic)
    if not candidates:
        fail_closed(result, "NO_EXECUTABLE_CANDIDATE")
        raise NoBetAbstention("NO_EXECUTABLE_CANDIDATE", "no executable candidate available")
    if diagnostic.get('policy_version') == 'displayed_markets_net_ev_v3':
        # The complete pool is persisted. Give the final selector the strongest
        # contract per market to keep ranking concise and bounded.
        per_market = {}
        for candidate in sorted(candidates, key=lambda c:(c.get('ranking_score',0),c['expected_value']), reverse=True):
            per_market.setdefault(candidate['market'], candidate)
        candidates = list(per_market.values())
    messages = build_selection_messages(home_team, away_team, candidates)

    def _call():
        content, _ = chat_structured_logprobs(
            model=model,
            messages=messages,
            options={"temperature": 0.0, "top_p": 0.9, "num_predict": 500},
            json_schema=SELECTION_SCHEMA,
            schema_name="deepseek_best_bet_selection",
            want_logprobs=False,
            allow_thinking=False,
            allow_strict_tool=True,
        )
        return json.loads(content)

    response, _runtime = execute_canonical(
        _call,
        budget=budget,
        purpose="deepseek_best_bet_selection",
        priority="P0",
        logical_id="deepseek_best_bet_selection",
    )
    selected = select_validated_candidate(result, diagnostic, chooser=lambda _: response)
    result["deepseek_best_bet"]["runtime"] = _runtime
    logger.info(
        "[DeepSeek-BestBet] selected market=%s selection=%s candidate_id=%s",
        selected["market"], selected["selection"], selected["market_candidate_id"],
    )
    return {"status": "VALID", "response": response, "candidate": selected}


def fail_closed(result: dict, reason: str, detail: str | None = None) -> None:
    prior = result.get('best_bet')
    result["best_bet"] = None
    result["deepseek_best_bet"] = {
        "selector": "deepseek", "validated": False, "reason": reason,
        "detail": (detail or "")[:240],
    }
    result['best_bet_suppressed'] = {'candidate':prior,'blocking_reason_codes':[reason], 'detail':(detail or '')[:240]}
