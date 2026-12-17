"""Minimal Slack Web API client for the OAuth v2 flow.

Only three methods are used: oauth.v2.access (code exchange), auth.test
(identity check of the new bot token) and auth.revoke. Calls are
synchronous `requests` calls (as in the GitHub connector); the service
runs them in a worker thread.

Safety rules enforced here:
* Secrets (client secret, authorization code, tokens) are never logged and
  never put in an exception message. Errors carry only a short, sanitised
  Slack error code such as "invalid_code".
* The client secret is sent as HTTP Basic credentials, not in the body.
* oauth.v2.access is never retried: the authorization code is single-use.
"""

import re
from dataclasses import dataclass
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import requests

SLACK_API_BASE_URL = "https://slack.com/api"
SLACK_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
_SAFE_CODE = re.compile(r"^[a-z0-9_]{1,64}$")


class SlackAPIError(Exception):
    """A Slack call failed. `code` is a sanitised, non-secret identifier."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SlackTokenExchange:
    access_token: str
    token_type: str
    scope: str
    bot_user_id: str
    team_id: str
    team_name: str
    is_enterprise_install: bool
    refresh_token: Optional[str]
    expires_in: Optional[int]

    def __repr__(self) -> str:  # never let a token reach a log via repr()
        return f"SlackTokenExchange(team_id={self.team_id!r}, bot_user_id={self.bot_user_id!r})"


@dataclass(frozen=True)
class SlackIdentity:
    team_id: str
    team_name: str
    bot_user_id: str


def build_authorize_url(
    *, client_id: str, redirect_uri: str, scopes: str, state: str
) -> str:
    query = urlencode(
        {"client_id": client_id, "scope": scopes, "redirect_uri": redirect_uri, "state": state}
    )
    return f"{SLACK_AUTHORIZE_URL}?{query}"


class SlackClient:
    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        api_base_url: str = SLACK_API_BASE_URL,
        timeout: float = 10.0,
    ):
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._base = api_base_url.rstrip("/")
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"SlackClient(client_id={self._client_id!r})"

    def _post(self, method: str, **kwargs: Any) -> Dict[str, Any]:
        try:
            response = requests.post(f"{self._base}/{method}", timeout=self._timeout, **kwargs)
        except requests.RequestException:
            raise SlackAPIError("slack_unreachable") from None
        if response.status_code != 200:
            raise SlackAPIError("slack_http_error")
        try:
            payload = response.json()
        except ValueError:
            raise SlackAPIError("slack_bad_response") from None
        if not isinstance(payload, dict):
            raise SlackAPIError("slack_bad_response")
        if not payload.get("ok"):
            code = payload.get("error")
            raise SlackAPIError(code if isinstance(code, str) and _SAFE_CODE.match(code) else "slack_error")
        return payload

    def exchange_code(self, code: str) -> SlackTokenExchange:
        payload = self._post(
            "oauth.v2.access",
            auth=(self._client_id, self._client_secret),
            data={"code": code, "redirect_uri": self._redirect_uri},
        )
        team = payload.get("team") or {}
        access_token = payload.get("access_token")
        bot_user_id = payload.get("bot_user_id")
        if not (
            isinstance(access_token, str)
            and access_token
            and isinstance(bot_user_id, str)
            and isinstance(team.get("id"), str)
        ):
            raise SlackAPIError("slack_bad_response")
        expires_in = payload.get("expires_in")
        refresh_token = payload.get("refresh_token")
        return SlackTokenExchange(
            access_token=access_token,
            token_type=str(payload.get("token_type") or ""),
            scope=str(payload.get("scope") or ""),
            bot_user_id=bot_user_id,
            team_id=team["id"],
            team_name=str(team.get("name") or ""),
            is_enterprise_install=bool(payload.get("is_enterprise_install")),
            refresh_token=refresh_token if isinstance(refresh_token, str) and refresh_token else None,
            expires_in=expires_in if isinstance(expires_in, int) else None,
        )

    def auth_test(self, bot_token: str) -> SlackIdentity:
        payload = self._post("auth.test", headers={"Authorization": f"Bearer {bot_token}"})
        team_id, bot_user_id = payload.get("team_id"), payload.get("user_id")
        if not (isinstance(team_id, str) and isinstance(bot_user_id, str)):
            raise SlackAPIError("slack_bad_response")
        return SlackIdentity(
            team_id=team_id, team_name=str(payload.get("team") or ""), bot_user_id=bot_user_id
        )

    def revoke(self, bot_token: str) -> bool:
        """True if the token is now invalid (revoked, or already invalid)."""
        try:
            payload = self._post("auth.revoke", headers={"Authorization": f"Bearer {bot_token}"})
        except SlackAPIError as exc:
            if exc.code in {"invalid_auth", "token_revoked", "account_inactive", "token_expired"}:
                return True
            raise
        return bool(payload.get("revoked", True))
