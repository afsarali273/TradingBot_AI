from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

import requests

from ai_engine.config import GITHUB_OAUTH_TOKEN_FILE, RUNTIME, read_json, write_json

LOGGER = logging.getLogger(__name__)

GITHUB_DEVICE_CODE_URL = "https://github.com/login/device/code"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"
GITHUB_COPILOT_TOKEN_URL = "https://api.github.com/copilot_internal/v2/token"
DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
DEFAULT_DEVICE_CLIENT_ID = "Iv1.b507a08c87ecfe98"


class GitHubOAuthService:
    """
    Implements GitHub Device Code OAuth flow similar to Copilot SDK style auth.
    """

    def __init__(self) -> None:
        self.client_id = (
            RUNTIME.github_client_id
            or os.getenv("GITHUB_DEVICE_CLIENT_ID", "")
            or DEFAULT_DEVICE_CLIENT_ID
        )

    def _load_token_data(self) -> dict[str, Any]:
        data = read_json(GITHUB_OAUTH_TOKEN_FILE, default={})
        if isinstance(data, dict):
            return data
        return {}

    def _save_token_data(self, data: dict[str, Any]) -> None:
        write_json(GITHUB_OAUTH_TOKEN_FILE, data)

    def clear_auth(self) -> None:
        self._save_token_data({})

    def is_authenticated(self) -> bool:
        token = self.get_access_token()
        return bool(token)

    def get_access_token(self) -> str:
        data = self._load_token_data()
        return str(data.get("access_token", "") or "")

    def get_copilot_token(self) -> str:
        data = self._load_token_data()
        return str(data.get("copilot_token", "") or "")

    def get_or_refresh_copilot_token(self) -> str:
        """Return the saved copilot_token, or re-exchange from access_token if missing/expired."""
        existing = self.get_copilot_token()
        if existing:
            return existing
        access_token = self.get_access_token()
        if not access_token:
            return ""
        new_token = self._exchange_copilot_token(access_token)
        if new_token:
            data = self._load_token_data()
            data["copilot_token"] = new_token
            self._save_token_data(data)
            LOGGER.info("Copilot token refreshed via access_token exchange.")
        return new_token

    def auth_state(self) -> dict[str, Any]:
        data = self._load_token_data()
        user = data.get("user", {}) if isinstance(data.get("user", {}), dict) else {}
        return {
            "authenticated": bool(data.get("access_token")),
            "hasCopilotToken": bool(data.get("copilot_token")),
            "scope": str(data.get("scope", "") or ""),
            "updatedAt": str(data.get("updated_at", "") or ""),
            "user": {
                "login": str(user.get("login", "") or ""),
                "id": user.get("id", ""),
            },
        }

    def start_device_authentication(self) -> dict[str, Any]:
        if not self.client_id:
            raise RuntimeError("Missing GITHUB_CLIENT_ID in environment")

        response = requests.post(
            GITHUB_DEVICE_CODE_URL,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            json={
                "client_id": self.client_id,
                "scope": "read:user copilot",
            },
            timeout=20,
        )

        if response.status_code >= 300:
            raise RuntimeError(f"Failed to get device code: {response.status_code} {response.text[:200]}")

        payload = response.json()
        return {
            "userCode": payload.get("user_code"),
            "verificationUri": payload.get("verification_uri"),
            "deviceCode": payload.get("device_code"),
            "interval": payload.get("interval", 5),
            "expiresIn": payload.get("expires_in", 900),
        }

    def poll_once(self, device_code: str) -> dict[str, Any]:
        if not self.client_id:
            raise RuntimeError("Missing GITHUB_CLIENT_ID in environment")

        response = requests.post(
            GITHUB_TOKEN_URL,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            json={
                "client_id": self.client_id,
                "device_code": device_code,
                "grant_type": DEVICE_GRANT_TYPE,
            },
            timeout=20,
        )

        payload = response.json()
        error = payload.get("error")
        if error:
            if error == "authorization_pending":
                return {"success": False, "pending": True}
            if error == "slow_down":
                return {"success": False, "pending": True, "slowDown": True}
            return {
                "success": False,
                "pending": False,
                "error": payload.get("error_description") or error,
            }

        access_token = payload.get("access_token")
        if not access_token:
            return {"success": False, "pending": False, "error": "No access token returned"}

        token_data = {
            "access_token": access_token,
            "token_type": payload.get("token_type", "bearer"),
            "scope": payload.get("scope", ""),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

        user_data = self._fetch_user(access_token)
        if user_data:
            token_data["user"] = user_data

        copilot_token = self._exchange_copilot_token(access_token)
        if copilot_token:
            token_data["copilot_token"] = copilot_token

        self._save_token_data(token_data)
        return {"success": True, "pending": False}

    def complete_authentication(self, device_code: str, interval: int = 5, expires_in: int = 900) -> bool:
        """
        Blocks and polls until success or timeout, matching your TS completeAuthentication behavior.
        """
        max_attempts = max(1, int(expires_in / max(interval, 1)))
        wait_seconds = max(interval, 1)

        for _ in range(max_attempts):
            result = self.poll_once(device_code)
            if result.get("success"):
                return True

            if result.get("pending"):
                if result.get("slowDown"):
                    wait_seconds += 5
                time.sleep(wait_seconds)
                continue

            return False

        return False

    def _fetch_user(self, access_token: str) -> dict[str, Any]:
        try:
            response = requests.get(
                GITHUB_USER_URL,
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                timeout=20,
            )
            if response.status_code >= 300:
                return {}
            payload = response.json()
            return {
                "login": payload.get("login", ""),
                "id": payload.get("id", ""),
            }
        except Exception:
            return {}

    def _exchange_copilot_token(self, access_token: str) -> str:
        try:
            response = requests.get(
                GITHUB_COPILOT_TOKEN_URL,
                headers={"Authorization": f"token {access_token}", "Accept": "application/json"},
                timeout=20,
            )
            if response.status_code >= 300:
                LOGGER.info("Copilot token exchange skipped: %s", response.status_code)
                return ""
            payload = response.json()
            return str(payload.get("token", "") or "")
        except Exception as exc:
            LOGGER.info("Copilot token exchange failed: %s", exc)
            return ""
