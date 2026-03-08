from __future__ import annotations

import json
import logging
from typing import Any

import requests

from ai_engine.config import RUNTIME
from ai_engine.github_oauth_service import GitHubOAuthService

LOGGER = logging.getLogger(__name__)

GITHUB_MODELS_ENDPOINT = "https://models.github.ai/inference/chat/completions"
GITHUB_COPILOT_ENDPOINT = "https://api.githubcopilot.com/chat/completions"


class GitHubCopilotSDK:
    """
    Thin SDK wrapper for GitHub Models API using either:
    1) OAuth access token saved by UI login flow
    2) GITHUB_TOKEN from environment
    """

    def __init__(self) -> None:
        self.oauth = GitHubOAuthService()

    def token(self) -> str:
        return self.oauth.get_access_token() or RUNTIME.github_token

    def copilot_api_token(self) -> str:
        """Return a copilot_token suitable for api.githubcopilot.com, refreshing if needed."""
        return self.oauth.get_or_refresh_copilot_token() or self.token()

    def is_available(self) -> bool:
        return bool(self.token())

    def chat_json(
        self,
        system_prompt: str,
        user_payload: dict[str, Any],
        model: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 250,
    ) -> dict[str, Any]:
        token = self.token()
        if not token:
            raise RuntimeError("No GitHub token available for Copilot/GitHub Models call.")

        configured_model = model or RUNTIME.github_models_model
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload)},
        ]

        # Try GitHub Copilot endpoint first, then GitHub Models with a full model fallback chain.
        copilot_tok = self.copilot_api_token()
        models_tok  = self.token()
        attempts = [
            # GitHub Copilot API (requires Copilot subscription)
            (GITHUB_COPILOT_ENDPOINT, False, "gpt-4o",                             copilot_tok),
            (GITHUB_COPILOT_ENDPOINT, False, "gpt-4o-mini",                        copilot_tok),
            # GitHub Models – OpenAI (quota may vary)
            (GITHUB_MODELS_ENDPOINT,  True,  configured_model,                     models_tok),
            (GITHUB_MODELS_ENDPOINT,  True,  "openai/gpt-4o-mini",                 models_tok),
            (GITHUB_MODELS_ENDPOINT,  True,  "openai/gpt-4o",                      models_tok),
            # GitHub Models – free/high-quota open-source models
            (GITHUB_MODELS_ENDPOINT,  True,  "meta/Llama-3.3-70B-Instruct",        models_tok),
            (GITHUB_MODELS_ENDPOINT,  True,  "meta/Llama-3-70B-Instruct",          models_tok),
            (GITHUB_MODELS_ENDPOINT,  True,  "mistral-ai/Mistral-small",            models_tok),
            (GITHUB_MODELS_ENDPOINT,  True,  "mistral-ai/Mistral-7B-Instruct-v0-3",models_tok),
        ]

        last_error: str = "unknown error"
        for endpoint, is_models, model_name, use_token in attempts:
            if not use_token:
                continue
            payload = {
                "model": model_name,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            headers = _copilot_headers(use_token, is_models)
            response = requests.post(endpoint, headers=headers, json=payload, timeout=30)
            if response.status_code < 300:
                data = response.json()
                content = (
                    data.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "{}")
                )
                if isinstance(content, list):
                    text_parts = [str(c.get("text", "")) for c in content if isinstance(c, dict)]
                    content = " ".join(text_parts).strip() or "{}"
                try:
                    parsed = json.loads(content)
                    if isinstance(parsed, dict):
                        return parsed
                except Exception:
                    LOGGER.warning("Copilot output was not strict JSON. Returning empty payload.")
                return {}
            last_error = f"{endpoint} error {response.status_code}: {response.text[:200]}"
            LOGGER.debug("Endpoint attempt failed (%s), trying next...", last_error)

        raise RuntimeError(f"GitHub Models error {last_error}")


def _copilot_headers(token: str, models_endpoint: bool) -> dict[str, str]:
    if models_endpoint:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
    import uuid

    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Editor-Version": "vscode/1.96.0",
        "Editor-Plugin-Version": "copilot-chat/0.26.7",
        "User-Agent": "GitHubCopilotChat/0.26.7",
        "Copilot-Integration-Id": "vscode-chat",
        "Openai-Organization": "github-copilot",
        "Openai-Intent": "conversation-panel",
        "X-Request-Id": f"req-{uuid.uuid4()}",
        "Vscode-Sessionid": f"sess-{uuid.uuid4()}",
        "Vscode-Machineid": f"mach-{uuid.uuid4()}",
    }
