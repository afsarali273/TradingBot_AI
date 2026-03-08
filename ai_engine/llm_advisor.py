from __future__ import annotations

import json
import logging
from typing import Any

from ai_engine.config import RUNTIME
from ai_engine.copilot_sdk import GitHubCopilotSDK

LOGGER = logging.getLogger(__name__)


class LLMAdvisor:
    """
    LLM helper for confidence adjustment.

    Priority:
    1) GitHub Copilot/GitHub Models via OAuth or GITHUB_TOKEN
    2) OpenAI API (optional fallback)
    3) Heuristic-only (no adjustment)
    """

    def __init__(self) -> None:
        self.copilot = GitHubCopilotSDK()
        self.openai_enabled = bool(RUNTIME.openai_api_key)

    def adjust_confidence(self, analyses: list[dict[str, Any]], sentiment: dict[str, float]) -> dict[str, float]:
        payload = {
            "task": "Return JSON mapping of coin to confidence adjustment in [-0.1, 0.1] for short-term BUY scalp bias.",
            "analyses": analyses,
            "sentiment": sentiment,
            "output_example": {"DOGE-USD": 0.03, "SHIB-USD": -0.02},
        }

        if self.copilot.is_available():
            out = self._adjust_with_copilot(payload)
            if out:
                return out

        if self.openai_enabled:
            out = self._adjust_with_openai(payload)
            if out:
                return out

        return {}

    def _clamp_adjustments(self, payload: dict[str, Any]) -> dict[str, float]:
        out: dict[str, float] = {}
        for coin, val in payload.items():
            try:
                out[str(coin)] = max(min(float(val), 0.1), -0.1)
            except Exception:
                continue
        return out

    def _adjust_with_copilot(self, payload: dict[str, Any]) -> dict[str, float]:
        try:
            parsed = self.copilot.chat_json(
                system_prompt=(
                    "You are a conservative crypto scalp assistant. "
                    "Output strict JSON object only, no markdown, no prose."
                ),
                user_payload=payload,
                model=RUNTIME.github_models_model,
                temperature=0.1,
                max_tokens=220,
            )
            out = self._clamp_adjustments(parsed)
            LOGGER.info("Copilot adjustments generated for %d coins", len(out))
            return out
        except Exception as exc:
            LOGGER.warning("Copilot adjustment failed: %s", exc)
            return {}

    def _adjust_with_openai(self, payload: dict[str, Any]) -> dict[str, float]:
        try:
            from openai import OpenAI

            client = OpenAI(api_key=RUNTIME.openai_api_key)
            resp = client.responses.create(
                model=RUNTIME.openai_model,
                input=[
                    {
                        "role": "system",
                        "content": "You are a conservative trading analyst. Output strict JSON only.",
                    },
                    {"role": "user", "content": json.dumps(payload)},
                ],
                temperature=0.1,
            )
            text = resp.output_text.strip()
            parsed = json.loads(text)
            out = self._clamp_adjustments(parsed)
            LOGGER.info("OpenAI adjustments generated for %d coins", len(out))
            return out
        except Exception as exc:
            LOGGER.warning("OpenAI adjustment failed: %s", exc)
            return {}
