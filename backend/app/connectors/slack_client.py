"""Minimal Slack Web API client for the OAuth v2 flow.

Methods used: oauth.v2.access (code exchange), auth.test (identity check
of the new bot token), auth.revoke and, since Stage 7B, conversations.list
(channel discovery; no messages are ever read here). Calls are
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
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import requests

SLACK_API_BASE_URL = "https://slack.com/api"
SLACK_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
_SAFE_CODE = re.compile(r"^[a-z0-9_]{1,64}$")
_CHANNEL_ID = re.compile(r"^[A-Z0-9]{3,32}$")

# conversations.list paging. Slack recommends <= 200 per page; the page cap
# is a defensive bound so a huge or misbehaving workspace cannot make one
# request loop (and hold a worker thread) indefinitely.
CHANNELS_PAGE_LIMIT = 200
CHANNELS_MAX_PAGES = 25
# A 429 is retried once if Slack asks for a short wait; longer waits are
# surfaced to the caller rather than blocking a worker thread.
MAX_RETRY_AFTER_SECONDS = 5
_FIELD_MAX = 500


class SlackAPIError(Exception):
    """A Slack call failed. `code` is a sanitised, non-secret identifier."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class SlackRateLimitedError(SlackAPIError):
    """Slack answered 429 / `ratelimited`. `retry_after` is in seconds."""

    def __init__(self, retry_after: Optional[int] = None):
        super().__init__("ratelimited")
        self.retry_after = retry_after


@dataclass(frozen=True)
class SlackChannel:
    """Channel metadata as returned by conversations.list (no messages)."""

    id: str
    name: str
    is_private: bool
    topic: str
    purpose: str
    num_members: Optional[int]
    is_member: bool
    is_archived: bool = False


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


def _retry_after(response: Any) -> Optional[int]:
    headers = getattr(response, "headers", None) or {}
    try:
        value = int(headers.get("Retry-After"))
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _text(value: Any) -> str:
    return value.strip()[:_FIELD_MAX] if isinstance(value, str) else ""


def _parse_channel(raw: Any) -> Optional[SlackChannel]:
    """One conversations.list entry, or None if it is malformed, archived or
    not a channel (defensive: Slack is asked for channels only, but a
    response is never trusted to be well formed)."""
    if not isinstance(raw, dict):
        return None
    channel_id, name = raw.get("id"), raw.get("name")
    if not (isinstance(channel_id, str) and _CHANNEL_ID.match(channel_id) and isinstance(name, str) and name):
        return None
    if raw.get("is_archived") or raw.get("is_im") or raw.get("is_mpim"):
        return None
    members = raw.get("num_members")
    return SlackChannel(
        id=channel_id,
        name=name[:_FIELD_MAX],
        is_private=bool(raw.get("is_private")),
        topic=_text((raw.get("topic") or {}).get("value") if isinstance(raw.get("topic"), dict) else None),
        purpose=_text((raw.get("purpose") or {}).get("value") if isinstance(raw.get("purpose"), dict) else None),
        num_members=members if isinstance(members, int) and not isinstance(members, bool) and members >= 0 else None,
        is_member=bool(raw.get("is_member")),
    )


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
        if response.status_code == 429:
            raise SlackRateLimitedError(_retry_after(response))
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
            if code == "ratelimited":
                raise SlackRateLimitedError(_retry_after(response))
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

    def list_channels(
        self, bot_token: str, *, include_private: bool
    ) -> Tuple[List[SlackChannel], bool]:
        """Discover channels the bot can see (conversations.list).

        Public channels are always requested; private ones only when the
        caller knows the token holds `groups:read` (otherwise Slack would
        reject the call with `missing_scope`). Archived channels are excluded
        by Slack and again here. Follows cursors up to CHANNELS_MAX_PAGES;
        returns (channels, truncated) where `truncated` means the cap was hit
        and more channels exist.
        """
        types = "public_channel,private_channel" if include_private else "public_channel"
        headers = {"Authorization": f"Bearer {bot_token}"}
        channels: Dict[str, SlackChannel] = {}
        cursor = ""
        for _page in range(CHANNELS_MAX_PAGES):
            data: Dict[str, Any] = {
                "types": types,
                "exclude_archived": "true",
                "limit": str(CHANNELS_PAGE_LIMIT),
            }
            if cursor:
                data["cursor"] = cursor
            payload = self._post_with_one_retry("conversations.list", headers=headers, data=data)
            raw_channels = payload.get("channels")
            if not isinstance(raw_channels, list):
                raise SlackAPIError("slack_bad_response")
            for raw in raw_channels:
                parsed = _parse_channel(raw)
                if parsed is not None:
                    channels[parsed.id] = parsed
            meta = payload.get("response_metadata")
            next_cursor = meta.get("next_cursor") if isinstance(meta, dict) else ""
            cursor = next_cursor.strip() if isinstance(next_cursor, str) else ""
            if not cursor:
                return list(channels.values()), False
        return list(channels.values()), True

    def _post_with_one_retry(self, method: str, **kwargs: Any) -> Dict[str, Any]:
        try:
            return self._post(method, **kwargs)
        except SlackRateLimitedError as exc:
            if exc.retry_after is None or exc.retry_after > MAX_RETRY_AFTER_SECONDS:
                raise
            time.sleep(exc.retry_after)
            return self._post(method, **kwargs)
