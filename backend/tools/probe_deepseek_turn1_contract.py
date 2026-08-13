"""Manual compatibility probe for DeepSeek strict structured output.

Run explicitly after a provider/model change.  It does not alter production
configuration, persist a decision, or promote the beta strict-tool adapter.
"""

from __future__ import annotations

import json

from backend.core import llm_provider
from backend.core.llm_runtime_policy import validate_turn1_payload
from backend.services.llm_service import _TURN1_SCHEMA


def main() -> None:
    original = llm_provider.DEEPSEEK_STRICT_TOOL_ENABLED
    llm_provider.DEEPSEEK_STRICT_TOOL_ENABLED = True
    try:
        content, _ = llm_provider.chat_structured_logprobs(
            model=llm_provider.OPENAI_MODEL,
            messages=[
                {"role": "system", "content": "Return JSON only."},
                {"role": "user", "content": (
                    "Return a valid JSON football verdict. Use Home advantage, Home, "
                    "moderate, Home, moderate, Over, lean and a short analysis."
                )},
            ],
            options={"temperature": 0.3, "num_predict": 300},
            json_schema=_TURN1_SCHEMA,
            want_logprobs=False,
            allow_thinking=False,
        )
        validated = validate_turn1_payload(json.loads(content))
        print(json.dumps({"status": "VALID", "payload": validated}, indent=2))
    finally:
        llm_provider.DEEPSEEK_STRICT_TOOL_ENABLED = original


if __name__ == "__main__":
    main()
