"""Stage 7A: Slack OAuth foundation.

Real FastAPI app + real JWT auth + in-memory SQLite (tests/_support.py).
Every Slack HTTP call is mocked; no real Slack credentials are needed.
"""

import base64
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
import requests
from sqlalchemy import select, text, update

from app.config.settings import Settings
from app.connectors import slack_client as slack_client_module
from app.models.connector import Connector
from app.models.oauth_state import OAuthState
from app.models.slack_installation import SlackInstallation
from app.models.workspace import Workspace
from app.security.token_crypto import CredentialCryptoError, TokenCipher
from tests._support import harness  # noqa: F401 - pytest fixture

KEY = TokenCipher.generate_key()
CLIENT_ID = "1234.5678"
CLIENT_SECRET = "super-secret-client-secret"
REDIRECT = "https://api.example.com/api/v1/connectors/slack/callback"
BOT_TOKEN = "test-slack-token-not-real"
REFRESH_TOKEN = "test-slack-token-not-real"
CODE = "auth-code-abc123"
BASE = "/api/v1/connectors/slack"


class FakeSlack:
    """Replaces requests.post inside the Slack client."""

    def __init__(self):
        self.calls = []
        self.oauth = {
            "ok": True, "access_token": BOT_TOKEN, "token_type": "bot",
            "scope": "channels:read,channels:history", "bot_user_id": "UBOT1", "app_id": "A1",
            "team": {"id": "T111", "name": "Acme Inc"}, "authed_user": {"id": "UHUMAN"},
        }
        self.auth_test = {"ok": True, "team_id": "T111", "team": "Acme Inc", "user_id": "UBOT1"}
        self.revoke = {"ok": True, "revoked": True}
        self.raise_for = set()  # method names that raise a network error

    def __call__(self, url, **kwargs):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, kwargs))
        if method in self.raise_for:
            raise requests.ConnectionError("boom: " + BOT_TOKEN)  # message must never leak
        payload = {"oauth.v2.access": self.oauth, "auth.test": self.auth_test, "auth.revoke": self.revoke}[method]
        return _Resp(payload)

    def methods(self):
        return [m for m, _ in self.calls]


class _Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        return self._payload


@pytest.fixture
def slack(monkeypatch):
    for name, value in {
        "SLACK_CLIENT_ID": CLIENT_ID, "SLACK_CLIENT_SECRET": CLIENT_SECRET,
        "SLACK_REDIRECT_URI": REDIRECT, "SLACK_TOKEN_ENCRYPTION_KEY": KEY,
        "FRONTEND_BASE_URL": "https://app.example.com",
    }.items():
        monkeypatch.setenv(name, value)
    fake = FakeSlack()
    monkeypatch.setattr(slack_client_module.requests, "post", fake)
    return fake


def _authorize(h, user, workspace):
    return h.client.post(f"{BASE}/authorize", json={"workspace_id": str(workspace.id)}, headers=h.headers(user))


def _state_from(response):
    return parse_qs(urlparse(response.json()["authorization_url"]).query)["state"][0]


def _callback(h, **params):
    return h.client.get(f"{BASE}/callback", params=params, follow_redirects=False)


def _redirect_params(response):
    assert response.status_code == 302
    location = urlparse(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}" == "https://app.example.com"
    assert location.path == "/integrations"
    return {k: v[0] for k, v in parse_qs(location.query).items()}


def _connect(h, user, workspace):
    state = _state_from(_authorize(h, user, workspace))
    return _redirect_params(_callback(h, code=CODE, state=state))


def _rows(h, model):
    async def go():
        async with h.session_factory() as s:
            return (await s.execute(select(model))).scalars().all()

    return h.run(go())


def _db_text_dump(h):
    """Every string column of every table, as one blob (to prove no plaintext secrets)."""

    async def go():
        out = []
        async with h.session_factory() as s:
            for table in ("connectors", "slack_installations", "oauth_states", "workspaces", "users"):
                rows = (await s.execute(text(f"SELECT * FROM {table}"))).all()
                out.append(repr(rows))
        return "\n".join(out)

    return h.run(go())


# ---------------------------------------------------------------------------
# Encryption
# ---------------------------------------------------------------------------


def test_encryption_round_trip_and_ciphertext_is_opaque():
    cipher = TokenCipher.from_encoded(KEY)
    sealed = cipher.encrypt(BOT_TOKEN, context="ctx")
    assert BOT_TOKEN not in sealed and "xoxb" not in sealed
    assert cipher.decrypt(sealed, context="ctx") == BOT_TOKEN
    # fresh nonce every time
    assert cipher.encrypt(BOT_TOKEN, context="ctx") != sealed


def test_wrong_key_wrong_context_and_tampering_all_fail_generically():
    cipher = TokenCipher.from_encoded(KEY)
    sealed = cipher.encrypt(BOT_TOKEN, context="ctx")
    other = TokenCipher.from_encoded(TokenCipher.generate_key())
    with pytest.raises(CredentialCryptoError) as wrong_key:
        other.decrypt(sealed, context="ctx")
    with pytest.raises(CredentialCryptoError):
        cipher.decrypt(sealed, context="other-context")
    raw = bytearray(base64.urlsafe_b64decode(sealed))
    raw[-1] ^= 1
    with pytest.raises(CredentialCryptoError):
        cipher.decrypt(base64.urlsafe_b64encode(bytes(raw)).decode(), context="ctx")
    for garbage in ("", "not base64 !!", "AAAA"):
        with pytest.raises(CredentialCryptoError):
            cipher.decrypt(garbage, context="ctx")
    # the error never carries plaintext, key or ciphertext
    text_ = str(wrong_key.value)
    assert BOT_TOKEN not in text_ and KEY not in text_ and sealed not in text_


@pytest.mark.parametrize("bad", ["", "short", "!!!!", base64.urlsafe_b64encode(b"x" * 16).decode(), base64.urlsafe_b64encode(b"x" * 33).decode()])
def test_invalid_encryption_keys_are_rejected(bad):
    with pytest.raises(CredentialCryptoError):
        TokenCipher.from_encoded(bad)


def test_generated_keys_are_valid_and_unique():
    a, b = TokenCipher.generate_key(), TokenCipher.generate_key()
    assert a != b
    TokenCipher.from_encoded(a)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _settings(monkeypatch, **env):
    for k in ("SLACK_CLIENT_ID", "SLACK_CLIENT_SECRET", "SLACK_REDIRECT_URI", "SLACK_TOKEN_ENCRYPTION_KEY", "ENVIRONMENT"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings(_env_file=None)


def test_slack_is_optional(monkeypatch):
    assert _settings(monkeypatch).slack_configured is False


def test_partial_slack_configuration_fails_without_leaking_values(monkeypatch):
    with pytest.raises(ValueError) as exc:
        _settings(monkeypatch, SLACK_CLIENT_ID=CLIENT_ID, SLACK_CLIENT_SECRET=CLIENT_SECRET)
    message = str(exc.value)
    assert "SLACK_REDIRECT_URI" in message and "SLACK_TOKEN_ENCRYPTION_KEY" in message
    assert CLIENT_SECRET not in message


def test_invalid_key_and_insecure_production_redirect_fail_at_startup(monkeypatch):
    full = {"SLACK_CLIENT_ID": CLIENT_ID, "SLACK_CLIENT_SECRET": CLIENT_SECRET, "SLACK_REDIRECT_URI": REDIRECT}
    with pytest.raises(ValueError) as exc:
        _settings(monkeypatch, SLACK_TOKEN_ENCRYPTION_KEY="not-a-key", **full)
    assert "not-a-key" not in str(exc.value)
    with pytest.raises(ValueError, match="https"):
        _settings(
            monkeypatch, SLACK_TOKEN_ENCRYPTION_KEY=KEY, ENVIRONMENT="production",
            DATABASE_URL="postgresql://u:p@h/db", SECRET_KEY="x" * 40,
            **{**full, "SLACK_REDIRECT_URI": "http://api.example.com/cb"},
        )
    assert _settings(monkeypatch, SLACK_TOKEN_ENCRYPTION_KEY=KEY, **full).slack_configured


def test_secrets_never_appear_in_settings_repr(monkeypatch):
    s = _settings(monkeypatch, SLACK_CLIENT_ID=CLIENT_ID, SLACK_CLIENT_SECRET=CLIENT_SECRET, SLACK_REDIRECT_URI=REDIRECT, SLACK_TOKEN_ENCRYPTION_KEY=KEY)
    assert CLIENT_SECRET not in repr(s) and KEY not in repr(s) and CLIENT_SECRET not in str(s)


# ---------------------------------------------------------------------------
# Authorization start + state
# ---------------------------------------------------------------------------


def test_authorize_requires_authentication(harness, slack):
    r = harness.client.post(f"{BASE}/authorize", json={"workspace_id": str(harness.workspace_a.id)})
    assert r.status_code == 401
    assert harness.client.get(f"{BASE}/status", params={"workspace_id": str(harness.workspace_a.id)}).status_code == 401
    assert harness.client.delete(f"{BASE}/{uuid4()}").status_code == 401


def test_authorize_returns_slack_url_and_stores_only_a_state_digest(harness, slack):
    r = _authorize(harness, harness.user_a, harness.workspace_a)
    assert r.status_code == 200
    body = r.json()
    assert body["expires_in"] == 600
    url = urlparse(body["authorization_url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "slack.com", "/oauth/v2/authorize")
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert q["client_id"] == CLIENT_ID
    assert q["redirect_uri"] == REDIRECT
    assert q["scope"] == "channels:read,groups:read,channels:history,groups:history"
    assert CLIENT_SECRET not in body["authorization_url"]

    state = q["state"]
    assert len(state) >= 40  # 256 bits of randomness, url-safe
    rows = _rows(harness, OAuthState)
    assert len(rows) == 1
    row = rows[0]
    assert row.state_hash != state and state not in _db_text_dump(harness)
    assert row.user_id == harness.user_a.id and row.workspace_id == harness.workspace_a.id
    assert row.consumed_at is None
    lifetime = (row.expires_at.replace(tzinfo=timezone.utc) - row.created_at.replace(tzinfo=timezone.utc)) if row.created_at else None
    assert timedelta(minutes=9) < (row.expires_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)) <= timedelta(minutes=10)
    assert lifetime is None or lifetime >= timedelta(0)


def test_every_authorization_gets_a_distinct_state(harness, slack):
    states = {_state_from(_authorize(harness, harness.user_a, harness.workspace_a)) for _ in range(5)}
    assert len(states) == 5


def test_authorize_rejects_a_workspace_the_user_does_not_own(harness, slack):
    r = _authorize(harness, harness.user_a, harness.workspace_b)
    assert r.status_code == 404 and r.json()["error"]["code"] == "WORKSPACE_NOT_FOUND"
    assert _rows(harness, OAuthState) == []


def test_authorize_reports_unconfigured_slack(harness, monkeypatch):
    # Settings also reads backend/.env, which on a developer machine usually holds real Slack
    # credentials; deleting the process variables alone would not make Slack "unconfigured".
    # Disable only the .env file for this test (production loading is unchanged), and pin the
    # four variables to unset in the process environment as well.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for k in ("SLACK_CLIENT_ID", "SLACK_CLIENT_SECRET", "SLACK_REDIRECT_URI", "SLACK_TOKEN_ENCRYPTION_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert not Settings.get_instance().slack_configured
    r = _authorize(harness, harness.user_a, harness.workspace_a)
    assert r.status_code == 503 and r.json()["error"]["code"] == "SLACK_NOT_CONFIGURED"


# ---------------------------------------------------------------------------
# Callback
# ---------------------------------------------------------------------------


def test_successful_callback_stores_encrypted_credentials_and_redirects(harness, slack):
    state = _state_from(_authorize(harness, harness.user_a, harness.workspace_a))
    r = _callback(harness, code=CODE, state=state)
    params = _redirect_params(r)
    assert params == {"slack": "connected", "workspace_id": str(harness.workspace_a.id)}
    assert r.headers["cache-control"] == "no-store"
    # nothing sensitive in the redirect
    for secret in (BOT_TOKEN, CODE, state, CLIENT_SECRET):
        assert secret not in r.headers["location"]

    assert slack.methods() == ["oauth.v2.access", "auth.test"]
    exchange = dict(slack.calls[0][1])
    assert exchange["data"] == {"code": CODE, "redirect_uri": REDIRECT}
    assert exchange["auth"] == (CLIENT_ID, CLIENT_SECRET)  # secret via Basic auth, not the body
    assert CLIENT_SECRET not in repr(exchange["data"])

    (connector,) = _rows(harness, Connector)
    assert (connector.type, connector.connection_name, connector.workspace_id) == ("slack", "Acme Inc", harness.workspace_a.id)
    (inst,) = _rows(harness, SlackInstallation)
    assert (inst.team_id, inst.team_name, inst.bot_user_id) == ("T111", "Acme Inc", "UBOT1")
    assert inst.scopes == "channels:read,channels:history"
    assert inst.connector_id == connector.id and inst.workspace_id == harness.workspace_a.id
    assert inst.encrypted_refresh_token is None and inst.token_expires_at is None
    # the state is spent
    assert _rows(harness, OAuthState)[0].consumed_at is not None


def test_no_plaintext_token_or_secret_is_stored_anywhere(harness, slack):
    _connect(harness, harness.user_a, harness.workspace_a)
    dump = _db_text_dump(harness)
    for secret in (BOT_TOKEN, "botTOKENvalue", CODE, CLIENT_SECRET, KEY):
        assert secret not in dump
    (inst,) = _rows(harness, SlackInstallation)
    assert inst.encrypted_bot_token != BOT_TOKEN
    # and it really decrypts - but only with the right key and this row's own context
    cipher = TokenCipher.from_encoded(KEY)
    ctx = f"lumora:slack:{inst.id}:{inst.connector_id}:{inst.workspace_id}:bot_token"
    assert cipher.decrypt(inst.encrypted_bot_token, context=ctx) == BOT_TOKEN
    with pytest.raises(CredentialCryptoError):
        cipher.decrypt(inst.encrypted_bot_token, context=ctx.replace(str(inst.workspace_id), str(uuid4())))


def test_rotation_metadata_is_stored_encrypted_but_not_acted_on(harness, slack):
    slack.oauth.update({"refresh_token": REFRESH_TOKEN, "expires_in": 43200})
    _connect(harness, harness.user_a, harness.workspace_a)
    (inst,) = _rows(harness, SlackInstallation)
    assert REFRESH_TOKEN not in _db_text_dump(harness)
    assert inst.encrypted_refresh_token and inst.token_expires_at is not None
    assert slack.methods() == ["oauth.v2.access", "auth.test"]  # no refresh call exists


def test_missing_and_invalid_state_are_rejected(harness, slack):
    assert _redirect_params(_callback(harness, code=CODE)) == {"slack": "error", "reason": "invalid_state"}
    assert _redirect_params(_callback(harness, code=CODE, state="")) == {"slack": "error", "reason": "invalid_state"}
    assert _redirect_params(_callback(harness, code=CODE, state="forged-state"))["reason"] == "invalid_state"
    assert slack.calls == []  # Slack was never contacted
    assert _rows(harness, SlackInstallation) == []


def test_expired_state_is_rejected(harness, slack):
    state = _state_from(_authorize(harness, harness.user_a, harness.workspace_a))

    async def expire():
        async with harness.session_factory() as s:
            await s.execute(update(OAuthState).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
            await s.commit()

    harness.run(expire())
    assert _redirect_params(_callback(harness, code=CODE, state=state))["reason"] == "invalid_state"
    assert slack.calls == [] and _rows(harness, SlackInstallation) == []


def test_state_is_single_use(harness, slack):
    state = _state_from(_authorize(harness, harness.user_a, harness.workspace_a))
    assert _redirect_params(_callback(harness, code=CODE, state=state))["slack"] == "connected"
    again = _redirect_params(_callback(harness, code=CODE, state=state))
    assert again == {"slack": "error", "reason": "invalid_state"}
    assert slack.methods().count("oauth.v2.access") == 1  # the replay never reached Slack
    assert len(_rows(harness, SlackInstallation)) == 1


def test_a_state_is_bound_to_the_user_that_started_it(harness, slack):
    """B cannot complete A's flow into B's workspace, and A's state never links Slack to B."""
    state_a = _state_from(_authorize(harness, harness.user_a, harness.workspace_a))
    params = _redirect_params(_callback(harness, code=CODE, state=state_a))
    assert params["workspace_id"] == str(harness.workspace_a.id)
    (inst,) = _rows(harness, SlackInstallation)
    assert inst.workspace_id == harness.workspace_a.id
    assert harness.client.get(f"{BASE}/status", params={"workspace_id": str(harness.workspace_b.id)}, headers=harness.headers(harness.user_b)).json() == {
        "connected": False, "connector_id": None, "team_id": None, "team_name": None, "scopes": [], "connected_at": None,
        "missing_scopes": [], "private_channels_available": False, "selected_channel_count": 0, "missing_history_scopes": [],
    }


def test_denied_authorization_is_handled_and_consumes_the_state(harness, slack):
    state = _state_from(_authorize(harness, harness.user_a, harness.workspace_a))
    params = _redirect_params(_callback(harness, error="access_denied", state=state))
    assert params["slack"] == "denied" and params["reason"] == "denied"
    assert slack.calls == [] and _rows(harness, SlackInstallation) == [] and _rows(harness, Connector) == []
    # a denial with a bad state reveals nothing and is just an invalid state
    assert _redirect_params(_callback(harness, error="access_denied", state="nope"))["reason"] == "invalid_state"
    # the spent state can't be reused for a "success"
    assert _redirect_params(_callback(harness, code=CODE, state=state))["reason"] == "invalid_state"


def test_callback_without_a_code_is_an_error(harness, slack):
    state = _state_from(_authorize(harness, harness.user_a, harness.workspace_a))
    assert _redirect_params(_callback(harness, state=state))["reason"] == "missing_code"


@pytest.mark.parametrize("slack_error", ["invalid_code", "bad_redirect_uri", "code_already_used"])
def test_slack_token_exchange_failure_stores_nothing(harness, slack, slack_error):
    slack.oauth = {"ok": False, "error": slack_error}
    params = _connect(harness, harness.user_a, harness.workspace_a)
    assert params["slack"] == "error" and params["reason"] == "exchange_failed"
    assert _rows(harness, Connector) == [] and _rows(harness, SlackInstallation) == []


def test_network_failure_during_exchange_is_handled_without_leaking(harness, slack, caplog):
    slack.raise_for = {"oauth.v2.access"}
    with caplog.at_level(logging.DEBUG):
        params = _connect(harness, harness.user_a, harness.workspace_a)
    assert params["reason"] == "exchange_failed"
    assert BOT_TOKEN not in caplog.text


def test_malformed_slack_responses_are_rejected(harness, slack):
    slack.oauth = {"ok": True, "access_token": BOT_TOKEN}  # missing team / bot user
    assert _connect(harness, harness.user_a, harness.workspace_a)["reason"] == "exchange_failed"
    assert _rows(harness, SlackInstallation) == []


def test_identity_verification_failure_revokes_the_unused_token(harness, slack):
    slack.auth_test = {"ok": False, "error": "invalid_auth"}
    assert _connect(harness, harness.user_a, harness.workspace_a)["reason"] == "verification_failed"
    assert slack.methods() == ["oauth.v2.access", "auth.test", "auth.revoke"]
    assert _rows(harness, SlackInstallation) == []


def test_team_mismatch_between_exchange_and_auth_test_is_rejected(harness, slack):
    slack.auth_test = {"ok": True, "team_id": "T999", "team": "Other", "user_id": "UBOT1"}
    assert _connect(harness, harness.user_a, harness.workspace_a)["reason"] == "verification_failed"
    assert "auth.revoke" in slack.methods() and _rows(harness, SlackInstallation) == []


def test_enterprise_grid_org_installs_are_not_supported(harness, slack):
    slack.oauth["is_enterprise_install"] = True
    assert _connect(harness, harness.user_a, harness.workspace_a)["reason"] == "unsupported_install"
    assert "auth.revoke" in slack.methods() and _rows(harness, SlackInstallation) == []


def test_non_bot_tokens_are_rejected(harness, slack):
    slack.oauth["token_type"] = "user"
    assert _connect(harness, harness.user_a, harness.workspace_a)["reason"] == "unsupported_install"


def test_reconnecting_the_same_team_refreshes_credentials_without_duplicating(harness, slack):
    _connect(harness, harness.user_a, harness.workspace_a)
    (first,) = _rows(harness, SlackInstallation)
    slack.oauth["access_token"] = "xoxb-new-token"
    assert _connect(harness, harness.user_a, harness.workspace_a)["slack"] == "connected"
    (second,) = _rows(harness, SlackInstallation)
    assert len(_rows(harness, Connector)) == 1
    assert second.id == first.id and second.connector_id == first.connector_id
    assert second.encrypted_bot_token != first.encrypted_bot_token
    assert "xoxb-new-token" not in _db_text_dump(harness)


def test_a_different_slack_team_cannot_silently_replace_an_existing_connection(harness, slack):
    _connect(harness, harness.user_a, harness.workspace_a)
    slack.oauth["team"] = {"id": "T222", "name": "Other Co"}
    slack.auth_test = {"ok": True, "team_id": "T222", "team": "Other Co", "user_id": "UBOT1"}
    params = _connect(harness, harness.user_a, harness.workspace_a)
    assert params["reason"] == "different_workspace_connected"
    assert "auth.revoke" in slack.methods()
    (inst,) = _rows(harness, SlackInstallation)
    assert inst.team_id == "T111"


def test_callback_after_the_workspace_was_deleted_is_handled(harness, slack):
    state = _state_from(_authorize(harness, harness.user_a, harness.workspace_a))

    async def delete_workspace():
        async with harness.session_factory() as s:
            await s.execute(text("DELETE FROM oauth_states"))
            await s.execute(text(f"DELETE FROM workspaces WHERE id = '{harness.workspace_a.id.hex}'"))
            await s.commit()

    harness.run(delete_workspace())
    # state row is gone with the workspace (cascade) -> invalid, nothing stored
    assert _redirect_params(_callback(harness, code=CODE, state=state))["reason"] == "invalid_state"
    assert _rows(harness, SlackInstallation) == []


def test_unexpected_errors_redirect_safely(harness, slack, monkeypatch, caplog):
    from app.services import slack_oauth_service as svc

    async def boom(self, **kwargs):
        raise RuntimeError("secret detail " + BOT_TOKEN)

    monkeypatch.setattr(svc.SlackOAuthService, "complete_authorization", boom)
    with caplog.at_level(logging.DEBUG):
        r = _callback(harness, code=CODE, state="x")
    assert _redirect_params(r) == {"slack": "error", "reason": "server_error"}
    assert BOT_TOKEN not in caplog.text and "secret detail" not in caplog.text


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def test_status_when_not_connected_and_when_connected(harness, slack):
    url = f"{BASE}/status"
    h = harness.headers(harness.user_a)
    params = {"workspace_id": str(harness.workspace_a.id)}
    assert harness.client.get(url, params=params, headers=h).json()["connected"] is False

    _connect(harness, harness.user_a, harness.workspace_a)
    body = harness.client.get(url, params=params, headers=h).json()
    assert body["connected"] is True
    assert body["team_name"] == "Acme Inc" and body["team_id"] == "T111"
    assert body["scopes"] == ["channels:read", "channels:history"]
    (connector,) = _rows(harness, Connector)
    assert body["connector_id"] == str(connector.id)
    # safe metadata only
    assert set(body) == {"connected", "connector_id", "team_id", "team_name", "scopes", "connected_at",
                         "missing_scopes", "private_channels_available", "selected_channel_count", "missing_history_scopes"}
    dumped = harness.client.get(url, params=params, headers=h).text
    for secret in (BOT_TOKEN, CODE, CLIENT_SECRET, "encrypted", "xoxb"):
        assert secret not in dumped


def test_status_is_isolated_between_users(harness, slack):
    _connect(harness, harness.user_a, harness.workspace_a)
    # B cannot look at A's workspace at all
    r = harness.client.get(f"{BASE}/status", params={"workspace_id": str(harness.workspace_a.id)}, headers=harness.headers(harness.user_b))
    assert r.status_code == 404
    # and B's own workspace is simply not connected
    r = harness.client.get(f"{BASE}/status", params={"workspace_id": str(harness.workspace_b.id)}, headers=harness.headers(harness.user_b))
    assert r.json()["connected"] is False


def test_slack_connector_is_listed_with_safe_fields_only(harness, slack):
    _connect(harness, harness.user_a, harness.workspace_a)
    r = harness.client.get("/api/v1/connectors", params={"workspace_id": str(harness.workspace_a.id)}, headers=harness.headers(harness.user_a))
    (item,) = r.json()
    assert item["type"] == "slack" and item["connection_name"] == "Acme Inc"
    assert BOT_TOKEN not in r.text and "encrypted" not in r.text


# ---------------------------------------------------------------------------
# Disconnect
# ---------------------------------------------------------------------------


def _connector_id(h):
    return str(_rows(h, Connector)[0].id)


def test_disconnect_revokes_the_decrypted_token_and_deletes_credentials(harness, slack):
    _connect(harness, harness.user_a, harness.workspace_a)
    slack.calls.clear()
    cid = _connector_id(harness)
    r = harness.client.delete(f"{BASE}/{cid}", headers=harness.headers(harness.user_a))
    assert r.status_code == 200 and r.json() == {"disconnected": True, "token_revoked": True}
    (method, kwargs), = slack.calls
    assert method == "auth.revoke" and kwargs["headers"] == {"Authorization": f"Bearer {BOT_TOKEN}"}
    assert _rows(harness, SlackInstallation) == [] and _rows(harness, Connector) == []
    assert BOT_TOKEN not in r.text


def test_disconnect_still_deletes_credentials_when_revocation_fails(harness, slack, caplog):
    _connect(harness, harness.user_a, harness.workspace_a)
    slack.raise_for = {"auth.revoke"}
    with caplog.at_level(logging.DEBUG):
        r = harness.client.delete(f"{BASE}/{_connector_id(harness)}", headers=harness.headers(harness.user_a))
    assert r.json() == {"disconnected": True, "token_revoked": False}
    assert _rows(harness, SlackInstallation) == []
    assert BOT_TOKEN not in caplog.text


def test_disconnect_treats_an_already_invalid_token_as_revoked(harness, slack):
    _connect(harness, harness.user_a, harness.workspace_a)
    slack.revoke = {"ok": False, "error": "token_revoked"}
    r = harness.client.delete(f"{BASE}/{_connector_id(harness)}", headers=harness.headers(harness.user_a))
    assert r.json()["token_revoked"] is True


def test_undecryptable_credentials_fail_safely_on_disconnect(harness, slack, monkeypatch, caplog):
    _connect(harness, harness.user_a, harness.workspace_a)
    slack.calls.clear()
    monkeypatch.setenv("SLACK_TOKEN_ENCRYPTION_KEY", TokenCipher.generate_key())  # wrong key now
    with caplog.at_level(logging.DEBUG):
        r = harness.client.delete(f"{BASE}/{_connector_id(harness)}", headers=harness.headers(harness.user_a))
    assert r.status_code == 200 and r.json() == {"disconnected": True, "token_revoked": False}
    assert slack.calls == []  # no garbage was sent to Slack
    assert _rows(harness, SlackInstallation) == []
    assert BOT_TOKEN not in caplog.text


def test_disconnect_is_isolated_between_users(harness, slack):
    _connect(harness, harness.user_a, harness.workspace_a)
    slack.calls.clear()
    cid = _connector_id(harness)
    r = harness.client.delete(f"{BASE}/{cid}", headers=harness.headers(harness.user_b))
    assert r.status_code == 404 and r.json()["error"]["code"] == "CONNECTOR_NOT_FOUND"
    assert slack.calls == []  # B could not trigger a revocation
    assert len(_rows(harness, SlackInstallation)) == 1 and len(_rows(harness, Connector)) == 1


def test_disconnect_rejects_non_slack_and_unknown_connectors(harness, slack):
    github = Connector(id=uuid4(), workspace_id=harness.workspace_a.id, type="github", connection_name="o/r", github_repo="o/r", active=True)

    async def add():
        async with harness.session_factory() as s:
            s.add(github)
            await s.commit()

    harness.run(add())
    for cid in (github.id, uuid4()):
        assert harness.client.delete(f"{BASE}/{cid}", headers=harness.headers(harness.user_a)).status_code == 404
    assert len(_rows(harness, Connector)) == 1  # the GitHub connector survives


def test_generic_connector_delete_refuses_slack_so_tokens_are_never_orphaned(harness, slack):
    _connect(harness, harness.user_a, harness.workspace_a)
    cid = _connector_id(harness)
    r = harness.client.delete(f"/api/v1/connectors/{cid}", headers=harness.headers(harness.user_a))
    assert r.status_code == 400 and r.json()["error"]["code"] == "USE_SLACK_DISCONNECT"
    assert len(_rows(harness, SlackInstallation)) == 1


def test_generic_connector_delete_is_unchanged_for_other_types(harness, slack):
    github = Connector(id=uuid4(), workspace_id=harness.workspace_a.id, type="github", connection_name="o/r", github_repo="o/r", active=True)

    async def add():
        async with harness.session_factory() as s:
            s.add(github)
            await s.commit()

    harness.run(add())
    r = harness.client.delete(f"/api/v1/connectors/{github.id}", headers=harness.headers(harness.user_a))
    assert r.status_code == 204
    assert harness.client.delete(f"/api/v1/connectors/{uuid4()}", headers=harness.headers(harness.user_a)).status_code == 404
    assert harness.client.delete(f"/api/v1/connectors/{github.id}", headers=harness.headers(harness.user_b)).status_code == 404


def test_deleting_the_connector_row_cascades_to_its_credentials(harness, slack):
    _connect(harness, harness.user_a, harness.workspace_a)

    async def delete_connector():
        async with harness.session_factory() as s:
            await s.execute(text("DELETE FROM connectors"))
            await s.commit()

    harness.run(delete_connector())
    assert _rows(harness, SlackInstallation) == []


# ---------------------------------------------------------------------------
# Whole-flow logging hygiene
# ---------------------------------------------------------------------------


def test_nothing_secret_is_logged_across_the_whole_flow(harness, slack, caplog):
    with caplog.at_level(logging.DEBUG):
        state = _state_from(_authorize(harness, harness.user_a, harness.workspace_a))
        _callback(harness, code=CODE, state=state)
        _callback(harness, code=CODE, state=state)  # replay
        harness.client.delete(f"{BASE}/{_connector_id(harness)}", headers=harness.headers(harness.user_a))
    # application loggers only: the HTTP test client's own debug lines echo the
    # request URL it was asked to fetch (uvicorn access logs are covered below)
    app_log = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith(("httpx", "httpcore", "asyncio", "aiosqlite")))
    for secret in (BOT_TOKEN, CODE, CLIENT_SECRET, KEY, state, REFRESH_TOKEN):
        assert secret not in app_log


def test_access_logs_redact_the_authorization_code_and_state():
    from app.security.log_redaction import RedactOAuthParams, redact_oauth_params

    path = f"/api/v1/connectors/slack/callback?code={CODE}&state=abc_DEF-123&other=1"
    cleaned = redact_oauth_params(path)
    assert CODE not in cleaned and "abc_DEF-123" not in cleaned and "other=1" in cleaned
    # unrelated URLs are untouched
    assert redact_oauth_params("/api/v1/search?code=x&state=y") == "/api/v1/search?code=x&state=y"

    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("1.2.3.4:5", "GET", path, "1.1", 302), None)
    assert RedactOAuthParams().filter(record)
    assert CODE not in record.getMessage() and "[REDACTED]" in record.getMessage()


def test_uvicorn_access_logger_has_the_redaction_filter_installed():
    import main  # noqa: F401 - importing the app installs it
    from app.security.log_redaction import RedactOAuthParams

    assert any(isinstance(f, RedactOAuthParams) for f in logging.getLogger("uvicorn.access").filters)


def test_slack_client_error_text_never_contains_a_token(monkeypatch):
    def failing_post(url, **kwargs):
        raise requests.ConnectionError("failed for " + BOT_TOKEN)

    monkeypatch.setattr(slack_client_module.requests, "post", failing_post)
    client = slack_client_module.SlackClient(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, redirect_uri=REDIRECT)
    with pytest.raises(slack_client_module.SlackAPIError) as exc:
        client.auth_test(BOT_TOKEN)
    assert BOT_TOKEN not in str(exc.value) and BOT_TOKEN not in repr(exc.value)
    assert exc.value.code == "slack_unreachable"
    assert CLIENT_SECRET not in repr(client)


def test_unknown_slack_error_strings_are_sanitised(monkeypatch):
    monkeypatch.setattr(slack_client_module.requests, "post", lambda url, **kw: _Resp({"ok": False, "error": "<script>" + BOT_TOKEN}))
    client = slack_client_module.SlackClient(client_id=CLIENT_ID, client_secret=CLIENT_SECRET, redirect_uri=REDIRECT)
    with pytest.raises(slack_client_module.SlackAPIError) as exc:
        client.auth_test("t")
    assert exc.value.code == "slack_error"
