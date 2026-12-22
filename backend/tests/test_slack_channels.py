"""Stage 7B: Slack channel discovery and selection.

Real FastAPI app + real JWT auth + in-memory SQLite (tests/_support.py).
Every Slack HTTP call is mocked; no real Slack credentials are needed.
"""

import logging
from uuid import uuid4

import pytest
import requests
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.config.settings import Settings
from app.connectors import slack_client as slack_client_module
from app.connectors.slack_client import SlackAPIError, SlackClient, _parse_channel
from app.models.slack_channel_selection import SlackChannelSelection
from app.models.slack_installation import SlackInstallation
from app.models.workspace import Workspace
from tests._support import harness  # noqa: F401 - pytest fixture
from tests.test_slack_oauth import (  # noqa: F401 - helpers and the shared env fixture pieces
    BASE,
    BOT_TOKEN,
    CLIENT_ID,
    CLIENT_SECRET,
    KEY,
    REDIRECT,
    FakeSlack,
    _connect,
    _db_text_dump,
    _rows,
)

TOKEN_B = "test-slack-token-for-user-b"
ALL_SCOPES = "channels:read,groups:read,channels:history"


def chan(cid, name, *, private=False, archived=False, topic="", purpose="", members=3, is_member=True):
    return {
        "id": cid, "name": name, "is_private": private, "is_archived": archived,
        "is_member": is_member, "num_members": members,
        "topic": {"value": topic}, "purpose": {"value": purpose},
    }


class _Resp:
    def __init__(self, payload, status=200, headers=None):
        self._payload, self.status_code, self.headers = payload, status, headers or {}

    def json(self):
        return self._payload


class ChannelSlack(FakeSlack):
    """FakeSlack plus conversations.list, keyed by bot token so tests can model two Slack teams."""

    def __init__(self):
        super().__init__()
        self.oauth["scope"] = ALL_SCOPES
        self.pages = {
            BOT_TOKEN: [[chan("C001", "general", topic="Company news"), chan("C002", "random")]],
            TOKEN_B: [[chan("C900", "team-b-only")]],
        }
        self.list_responses = []  # queued overrides: _Resp or Exception

    def __call__(self, url, **kwargs):
        method = url.rsplit("/", 1)[-1]
        if method != "conversations.list":
            return super().__call__(url, **kwargs)
        self.calls.append((method, kwargs))
        if self.list_responses:
            item = self.list_responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        token = kwargs["headers"]["Authorization"].split(" ", 1)[1]
        data = kwargs["data"]
        pages = self.pages[token]
        index = int(data["cursor"][1:]) if data.get("cursor") else 0
        types = data["types"].split(",")
        page = [c for c in pages[index] if "private_channel" in types or not c["is_private"]]
        meta = {"next_cursor": f"p{index + 1}" if index + 1 < len(pages) else ""}
        return _Resp({"ok": True, "channels": page, "response_metadata": meta})

    def list_calls(self):
        return [kw for m, kw in self.calls if m == "conversations.list"]


@pytest.fixture
def slack(monkeypatch):
    for name, value in {
        "SLACK_CLIENT_ID": CLIENT_ID, "SLACK_CLIENT_SECRET": CLIENT_SECRET,
        "SLACK_REDIRECT_URI": REDIRECT, "SLACK_TOKEN_ENCRYPTION_KEY": KEY,
        "FRONTEND_BASE_URL": "https://app.example.com",
    }.items():
        monkeypatch.setenv(name, value)
    fake = ChannelSlack()
    monkeypatch.setattr(slack_client_module.requests, "post", fake)
    monkeypatch.setattr(slack_client_module.time, "sleep", lambda _s: None)
    return fake


def connected(h, slack):
    """Connect user A's workspace; returns its auth headers and query params."""
    _connect(h, h.user_a, h.workspace_a)
    return h.headers(h.user_a), {"workspace_id": str(h.workspace_a.id)}


def connect_b(h, slack):
    slack.oauth["access_token"] = TOKEN_B
    _connect(h, h.user_b, h.workspace_b)
    slack.oauth["access_token"] = BOT_TOKEN
    return h.headers(h.user_b), {"workspace_id": str(h.workspace_b.id)}


def get_channels(h, headers, params):
    return h.client.get(f"{BASE}/channels", params=params, headers=headers)


def put_selection(h, headers, workspace_id, ids):
    return h.client.put(
        f"{BASE}/channels/selection", json={"workspace_id": str(workspace_id), "channel_ids": ids}, headers=headers
    )


def selection_rows(h):
    return _rows(h, SlackChannelSelection)


def set_scopes(h, scopes):
    async def go():
        async with h.session_factory() as s:
            await s.execute(update(SlackInstallation).values(scopes=scopes))
            await s.commit()

    h.run(go())


def err(r):
    return r.json()["error"]["code"]


# --------------------------------------------------------------------- discovery


def test_discovers_public_channels_with_metadata(harness, slack):
    headers, params = connected(harness, slack)
    r = get_channels(harness, headers, params)
    assert r.status_code == 200
    body = r.json()
    assert [c["id"] for c in body["channels"]] == ["C001", "C002"]
    general = body["channels"][0]
    assert general == {
        "id": "C001", "name": "general", "is_private": False, "topic": "Company news",
        "purpose": "", "num_members": 3, "is_member": True, "selected": False,
    }
    assert body["truncated"] is False and body["missing_scopes"] == []
    (call,) = slack.list_calls()
    assert call["headers"] == {"Authorization": f"Bearer {BOT_TOKEN}"}
    assert call["data"]["exclude_archived"] == "true" and call["data"]["limit"] == "200"


def test_discovers_private_channels_when_groups_read_was_granted(harness, slack):
    slack.pages[BOT_TOKEN] = [[chan("C001", "general"), chan("G001", "secret-plans", private=True, purpose="Hush")]]
    headers, params = connected(harness, slack)
    body = get_channels(harness, headers, params).json()
    assert body["private_channels_available"] is True
    private = [c for c in body["channels"] if c["is_private"]]
    assert [c["id"] for c in private] == ["G001"] and private[0]["purpose"] == "Hush"
    assert "private_channel" in slack.list_calls()[0]["data"]["types"]


def test_without_groups_read_only_public_channels_are_requested_and_reauth_is_signalled(harness, slack):
    slack.oauth["scope"] = "channels:read,channels:history"  # an installation from before 7B
    slack.pages[BOT_TOKEN] = [[chan("C001", "general"), chan("G001", "secret-plans", private=True)]]
    headers, params = connected(harness, slack)
    body = get_channels(harness, headers, params).json()
    assert body["private_channels_available"] is False
    assert body["missing_scopes"] == ["groups:read"]
    assert [c["id"] for c in body["channels"]] == ["C001"]
    assert slack.list_calls()[0]["data"]["types"] == "public_channel"  # never asks Slack for private ones
    status = harness.client.get(f"{BASE}/status", params=params, headers=headers).json()
    assert status["missing_scopes"] == ["groups:read"] and status["private_channels_available"] is False


def test_an_operator_who_dropped_groups_read_is_not_told_to_reauthorize(harness, slack, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_SCOPES", "channels:read,channels:history")
    slack.oauth["scope"] = "channels:read,channels:history"
    headers, params = connected(harness, slack)
    body = get_channels(harness, headers, params).json()
    assert body["missing_scopes"] == [] and body["private_channels_available"] is False


def test_missing_channels_read_is_a_clear_conflict_and_never_calls_slack(harness, slack):
    headers, params = connected(harness, slack)
    set_scopes(harness, "channels:history")
    before = len(slack.calls)
    r = get_channels(harness, headers, params)
    assert r.status_code == 409 and err(r) == "SLACK_SCOPE_MISSING"
    assert len(slack.calls) == before


def test_slack_saying_missing_scope_is_reported_the_same_way(harness, slack):
    headers, params = connected(harness, slack)
    slack.list_responses.append(_Resp({"ok": False, "error": "missing_scope"}))
    r = get_channels(harness, headers, params)
    assert r.status_code == 409 and err(r) == "SLACK_SCOPE_MISSING"


def test_pagination_follows_cursors_across_pages(harness, slack):
    slack.pages[BOT_TOKEN] = [
        [chan("C001", "alpha")], [chan("C002", "bravo"), chan("C003", "charlie")], [chan("C004", "delta")],
    ]
    headers, params = connected(harness, slack)
    body = get_channels(harness, headers, params).json()
    assert [c["id"] for c in body["channels"]] == ["C001", "C002", "C003", "C004"]
    cursors = [c["data"].get("cursor") for c in slack.list_calls()]
    assert cursors == [None, "p1", "p2"]


def test_pagination_is_capped_and_reports_truncation(harness, slack, monkeypatch):
    monkeypatch.setattr(slack_client_module, "CHANNELS_MAX_PAGES", 2)
    slack.pages[BOT_TOKEN] = [[chan("C001", "a")], [chan("C002", "b")], [chan("C003", "c")], [chan("C004", "d")]]
    headers, params = connected(harness, slack)
    body = get_channels(harness, headers, params).json()
    assert body["truncated"] is True and len(body["channels"]) == 2
    assert len(slack.list_calls()) == 2


def test_archived_channels_are_excluded_even_if_slack_returns_them(harness, slack):
    slack.pages[BOT_TOKEN] = [[chan("C001", "live"), chan("C002", "old", archived=True)]]
    headers, params = connected(harness, slack)
    assert [c["id"] for c in get_channels(harness, headers, params).json()["channels"]] == ["C001"]


def test_an_empty_workspace_lists_no_channels(harness, slack):
    slack.pages[BOT_TOKEN] = [[]]
    headers, params = connected(harness, slack)
    r = get_channels(harness, headers, params)
    assert r.status_code == 200 and r.json()["channels"] == []


def test_malformed_channel_entries_are_skipped():
    assert _parse_channel("nope") is None
    assert _parse_channel({"id": "lowercase", "name": "x"}) is None
    assert _parse_channel({"id": "C001"}) is None
    assert _parse_channel({"id": "D001", "name": "dm", "is_im": True}) is None
    ok = _parse_channel({"id": "C001", "name": "x", "num_members": True, "topic": "bad", "purpose": None})
    assert ok.num_members is None and ok.topic == "" and ok.purpose == ""


@pytest.mark.parametrize("payload", [{"ok": False, "error": "internal_error"}, {"ok": True, "channels": "nope"}])
def test_slack_errors_become_a_generic_bad_gateway(harness, slack, payload):
    headers, params = connected(harness, slack)
    slack.list_responses.append(_Resp(payload))
    r = get_channels(harness, headers, params)
    assert r.status_code == 502 and err(r) == "SLACK_UNAVAILABLE"
    assert BOT_TOKEN not in r.text


def test_network_failures_never_leak_the_token(harness, slack):
    headers, params = connected(harness, slack)
    slack.list_responses.append(requests.ConnectionError("boom " + BOT_TOKEN))
    r = get_channels(harness, headers, params)
    assert r.status_code == 502 and BOT_TOKEN not in r.text


@pytest.mark.parametrize("code", ["token_revoked", "invalid_auth", "token_expired", "account_inactive", "not_authed"])
def test_a_revoked_or_expired_token_asks_for_reconnect_and_keeps_the_connection(harness, slack, code):
    headers, params = connected(harness, slack)
    slack.list_responses.append(_Resp({"ok": False, "error": code}))
    r = get_channels(harness, headers, params)
    assert r.status_code == 409 and err(r) == "SLACK_TOKEN_INVALID"
    assert harness.client.get(f"{BASE}/status", params=params, headers=headers).json()["connected"] is True


def test_a_short_rate_limit_is_retried_once(harness, slack):
    headers, params = connected(harness, slack)
    slack.list_responses.append(_Resp({}, status=429, headers={"Retry-After": "2"}))
    r = get_channels(harness, headers, params)
    assert r.status_code == 200 and len(slack.list_calls()) == 2


def test_a_long_or_persistent_rate_limit_is_surfaced_with_retry_after(harness, slack):
    headers, params = connected(harness, slack)
    slack.list_responses.append(_Resp({}, status=429, headers={"Retry-After": "60"}))
    r = get_channels(harness, headers, params)
    assert r.status_code == 429 and err(r) == "SLACK_RATE_LIMITED" and r.headers["Retry-After"] == "60"
    assert len(slack.list_calls()) == 1
    slack.list_responses.extend([_Resp({}, status=429, headers={"Retry-After": "1"})] * 2)
    r = get_channels(harness, headers, params)
    assert r.status_code == 429 and len(slack.list_calls()) == 3  # exactly one retry


def test_ratelimited_in_a_200_body_is_handled_too(harness, slack):
    headers, params = connected(harness, slack)
    slack.list_responses.append(_Resp({"ok": False, "error": "ratelimited"}))
    assert get_channels(harness, headers, params).status_code == 429


def test_client_rejects_non_json_and_http_errors():
    client = SlackClient(client_id="1", client_secret="s", redirect_uri="https://x")
    real = slack_client_module.requests.post
    try:
        slack_client_module.requests.post = lambda *a, **k: _Resp(None, status=500)
        with pytest.raises(SlackAPIError) as e:
            client.list_channels("tok", include_private=False)
        assert e.value.code == "slack_http_error"
    finally:
        slack_client_module.requests.post = real


# --------------------------------------------------------------------- access control


def test_endpoints_require_authentication(harness, slack):
    ws = str(harness.workspace_a.id)
    assert harness.client.get(f"{BASE}/channels", params={"workspace_id": ws}).status_code == 401
    assert harness.client.put(f"{BASE}/channels/selection", json={"workspace_id": ws, "channel_ids": []}).status_code == 401


def test_another_users_workspace_is_not_found(harness, slack):
    connected(harness, slack)
    other = harness.headers(harness.user_b)
    r = get_channels(harness, other, {"workspace_id": str(harness.workspace_a.id)})
    assert r.status_code == 404 and err(r) == "WORKSPACE_NOT_FOUND"
    r = put_selection(harness, other, harness.workspace_a.id, ["C001"])
    assert r.status_code == 404 and err(r) == "WORKSPACE_NOT_FOUND"
    assert selection_rows(harness) == []


def test_an_unconnected_workspace_is_a_clear_404(harness, slack):
    headers = harness.headers(harness.user_a)
    params = {"workspace_id": str(harness.workspace_a.id)}
    r = get_channels(harness, headers, params)
    assert r.status_code == 404 and err(r) == "SLACK_NOT_CONNECTED"
    assert put_selection(harness, headers, harness.workspace_a.id, ["C001"]).status_code == 404


def test_unknown_workspace_ids_are_not_found(harness, slack):
    headers = harness.headers(harness.user_a)
    assert get_channels(harness, headers, {"workspace_id": str(uuid4())}).status_code == 404


# --------------------------------------------------------------------- saving


def test_saves_a_selection_with_metadata_taken_from_slack(harness, slack):
    slack.pages[BOT_TOKEN] = [[chan("C001", "general", topic="News", members=42), chan("G001", "secret", private=True, purpose="P")]]
    headers, params = connected(harness, slack)
    r = put_selection(harness, headers, harness.workspace_a.id, ["G001", "C001"])
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert [c["id"] for c in body["selected"]] == ["C001", "G001"]
    assert body["selected"][0] == {"id": "C001", "name": "general", "is_private": False, "topic": "News", "purpose": "", "num_members": 42}
    assert body["selected"][1]["is_private"] is True and body["selected"][1]["purpose"] == "P"
    rows = {r.channel_id: r for r in selection_rows(harness)}
    assert rows["C001"].name == "general" and rows["C001"].num_members == 42 and rows["G001"].is_private is True
    listing = get_channels(harness, headers, params).json()
    assert {c["id"]: c["selected"] for c in listing["channels"]} == {"C001": True, "G001": True}


def test_the_browser_cannot_supply_channel_metadata(harness, slack):
    headers, _ = connected(harness, slack)
    r = harness.client.put(
        f"{BASE}/channels/selection",
        json={"workspace_id": str(harness.workspace_a.id), "channel_ids": ["C001"], "name": "pwned", "is_private": True},
        headers=headers,
    )
    assert r.status_code == 200 and r.json()["selected"][0]["name"] == "general"
    assert selection_rows(harness)[0].is_private is False


def test_updating_and_deselecting_replaces_the_selection(harness, slack):
    headers, params = connected(harness, slack)
    wid = harness.workspace_a.id
    assert put_selection(harness, headers, wid, ["C001", "C002"]).json()["count"] == 2
    again = put_selection(harness, headers, wid, ["C002"]).json()
    assert [c["id"] for c in again["selected"]] == ["C002"]
    assert [r.channel_id for r in selection_rows(harness)] == ["C002"]
    # refresh of kept rows: a rename at Slack is picked up
    slack.pages[BOT_TOKEN] = [[chan("C001", "general"), chan("C002", "renamed")]]
    put_selection(harness, headers, wid, ["C002"])
    assert selection_rows(harness)[0].name == "renamed"
    assert harness.client.get(f"{BASE}/status", params=params, headers=headers).json()["selected_channel_count"] == 1


def test_duplicate_ids_are_stored_once(harness, slack):
    headers, _ = connected(harness, slack)
    r = put_selection(harness, headers, harness.workspace_a.id, ["C001", "C001", "C001"])
    assert r.json()["count"] == 1 and len(selection_rows(harness)) == 1


def test_an_empty_list_clears_the_selection_without_contacting_slack(harness, slack):
    headers, _ = connected(harness, slack)
    wid = harness.workspace_a.id
    put_selection(harness, headers, wid, ["C001"])
    slack.list_responses.append(_Resp({"ok": False, "error": "token_revoked"}))  # would fail if called
    calls = len(slack.calls)
    r = put_selection(harness, headers, wid, [])
    assert r.status_code == 200 and r.json() == {"selected": [], "count": 0, "removed_documents": 0, "cleanup_pending": False}
    assert len(slack.calls) == calls and selection_rows(harness) == []


def test_invalid_or_inaccessible_ids_are_rejected_and_change_nothing(harness, slack):
    headers, _ = connected(harness, slack)
    wid = harness.workspace_a.id
    put_selection(harness, headers, wid, ["C001"])
    r = put_selection(harness, headers, wid, ["C002", "C404"])  # C404 doesn't exist
    assert r.status_code == 422 and err(r) == "SLACK_CHANNEL_NOT_ACCESSIBLE"
    assert "C404" not in r.text
    assert [x.channel_id for x in selection_rows(harness)] == ["C001"]  # unchanged: all or nothing


@pytest.mark.parametrize("bad", ["c001", "C 1", "", "C" * 40, "../etc", "C001;DROP"])
def test_malformed_channel_ids_are_rejected_before_any_slack_call(harness, slack, bad):
    headers, _ = connected(harness, slack)
    calls = len(slack.calls)
    r = put_selection(harness, headers, harness.workspace_a.id, [bad])
    assert r.status_code == 422 and len(slack.calls) == calls


def test_too_many_ids_are_rejected(harness, slack):
    headers, _ = connected(harness, slack)
    ids = [f"C{n:05d}" for n in range(1001)]
    assert put_selection(harness, headers, harness.workspace_a.id, ids).status_code == 422


def test_a_private_channel_is_not_selectable_without_groups_read(harness, slack):
    slack.oauth["scope"] = "channels:read,channels:history"
    slack.pages[BOT_TOKEN] = [[chan("C001", "general"), chan("G001", "secret", private=True)]]
    headers, _ = connected(harness, slack)
    r = put_selection(harness, headers, harness.workspace_a.id, ["G001"])
    assert r.status_code == 422 and selection_rows(harness) == []


def test_saving_with_a_revoked_token_reports_reconnect_and_keeps_the_old_selection(harness, slack):
    headers, _ = connected(harness, slack)
    wid = harness.workspace_a.id
    put_selection(harness, headers, wid, ["C001"])
    slack.list_responses.append(_Resp({"ok": False, "error": "token_revoked"}))
    r = put_selection(harness, headers, wid, ["C002"])
    assert r.status_code == 409 and err(r) == "SLACK_TOKEN_INVALID"
    assert [x.channel_id for x in selection_rows(harness)] == ["C001"]


def test_channels_slack_no_longer_lists_are_reported_as_unavailable(harness, slack):
    headers, params = connected(harness, slack)
    put_selection(harness, headers, harness.workspace_a.id, ["C001", "C002"])
    slack.pages[BOT_TOKEN] = [[chan("C002", "random")]]  # C001 archived/removed
    body = get_channels(harness, headers, params).json()
    assert [c["id"] for c in body["channels"]] == ["C002"]
    assert body["unavailable_selected"] == [{"id": "C001", "name": "general", "is_private": False}]
    # saving the visible selection drops the stale one
    put_selection(harness, headers, harness.workspace_a.id, ["C002"])
    assert [r.channel_id for r in selection_rows(harness)] == ["C002"]


# --------------------------------------------------------------------- isolation & lifecycle


def test_selections_never_leak_between_users_or_workspaces(harness, slack):
    headers_a, params_a = connected(harness, slack)
    headers_b, params_b = connect_b(harness, slack)
    put_selection(harness, headers_a, harness.workspace_a.id, ["C001"])

    listing_b = get_channels(harness, headers_b, params_b).json()
    assert [c["id"] for c in listing_b["channels"]] == ["C900"]
    assert all(c["selected"] is False for c in listing_b["channels"])
    assert harness.client.get(f"{BASE}/status", params=params_b, headers=headers_b).json()["selected_channel_count"] == 0
    # B cannot select A's channel: B's Slack team doesn't list it
    r = put_selection(harness, headers_b, harness.workspace_b.id, ["C001"])
    assert r.status_code == 422
    # each user's rows hang off their own installation only
    assert put_selection(harness, headers_b, harness.workspace_b.id, ["C900"]).status_code == 200
    installations = {i.workspace_id: i.id for i in _rows(harness, SlackInstallation)}
    by_installation = {}
    for row in selection_rows(harness):
        by_installation.setdefault(row.installation_id, []).append(row.channel_id)
    assert by_installation == {installations[harness.workspace_a.id]: ["C001"], installations[harness.workspace_b.id]: ["C900"]}
    assert get_channels(harness, headers_a, params_a).json()["channels"][0]["selected"] is True


def test_a_workspace_id_belonging_to_another_user_cannot_be_used_in_put(harness, slack):
    headers_a, _ = connected(harness, slack)
    connect_b(harness, slack)
    r = put_selection(harness, headers_a, harness.workspace_b.id, ["C900"])
    assert r.status_code == 404 and not selection_rows(harness)


def test_selections_persist_in_a_fresh_database_session(harness, slack):
    headers, params = connected(harness, slack)
    put_selection(harness, headers, harness.workspace_a.id, ["C002"])

    async def go():
        async with harness.session_factory() as fresh:
            return (await fresh.execute(select(SlackChannelSelection))).scalars().all()

    (row,) = harness.run(go())
    assert row.channel_id == "C002" and row.name == "random" and row.created_at is not None
    listing = get_channels(harness, headers, params).json()
    assert {c["id"]: c["selected"] for c in listing["channels"]} == {"C001": False, "C002": True}


def test_a_channel_can_be_stored_once_per_installation(harness, slack):
    headers, _ = connected(harness, slack)
    put_selection(harness, headers, harness.workspace_a.id, ["C001"])
    (existing,) = selection_rows(harness)

    async def go():
        async with harness.session_factory() as s:
            s.add(SlackChannelSelection(installation_id=existing.installation_id, channel_id="C001", name="dup", is_private=False))
            await s.commit()

    with pytest.raises(IntegrityError):
        harness.run(go())


def test_reauthorizing_keeps_selections_and_adds_the_new_scope_without_duplicates(harness, slack):
    slack.oauth["scope"] = "channels:read,channels:history"
    headers, params = connected(harness, slack)
    put_selection(harness, headers, harness.workspace_a.id, ["C001"])
    assert harness.client.get(f"{BASE}/status", params=params, headers=headers).json()["missing_scopes"] == ["groups:read"]

    slack.oauth["scope"] = ALL_SCOPES  # the user reauthorizes after adding groups:read
    _connect(harness, harness.user_a, harness.workspace_a)
    status = harness.client.get(f"{BASE}/status", params=params, headers=headers).json()
    assert status["missing_scopes"] == [] and status["private_channels_available"] is True
    assert status["selected_channel_count"] == 1
    assert [r.channel_id for r in selection_rows(harness)] == ["C001"] and len(_rows(harness, SlackInstallation)) == 1


def test_disconnect_removes_the_selection(harness, slack):
    headers, params = connected(harness, slack)
    put_selection(harness, headers, harness.workspace_a.id, ["C001", "C002"])
    connector_id = harness.client.get(f"{BASE}/status", params=params, headers=headers).json()["connector_id"]
    assert harness.client.delete(f"{BASE}/{connector_id}", headers=headers).status_code == 200
    assert selection_rows(harness) == []
    # reconnecting starts with an empty selection
    _connect(harness, harness.user_a, harness.workspace_a)
    assert harness.client.get(f"{BASE}/status", params=params, headers=headers).json()["selected_channel_count"] == 0


def test_deleting_the_workspace_cascades_to_selections(harness, slack):
    headers, _ = connected(harness, slack)
    put_selection(harness, headers, harness.workspace_a.id, ["C001"])

    async def go():
        async with harness.session_factory() as s:
            await s.execute(delete(Workspace).where(Workspace.id == harness.workspace_a.id))
            await s.commit()

    harness.run(go())
    assert selection_rows(harness) == []


# --------------------------------------------------------------------- secrets


def test_no_credentials_in_responses_database_selection_rows_or_logs(harness, slack, caplog):
    caplog.set_level(logging.DEBUG)
    headers, params = connected(harness, slack)
    slack.list_responses.append(_Resp({"ok": False, "error": "token_revoked"}))
    responses = [get_channels(harness, headers, params)]  # revoked path
    responses += [
        get_channels(harness, headers, params),
        put_selection(harness, headers, harness.workspace_a.id, ["C001"]),
        harness.client.get(f"{BASE}/status", params=params, headers=headers),
    ]
    for r in responses:
        for secret in (BOT_TOKEN, CLIENT_SECRET, KEY, "encrypted", "Bearer"):
            assert secret not in r.text
    app_logs = "\n".join(rec.getMessage() for rec in caplog.records if rec.name.startswith("app."))
    for secret in (BOT_TOKEN, CLIENT_SECRET, KEY, "Bearer"):
        assert secret not in app_logs
    assert BOT_TOKEN not in _db_text_dump(harness)


def test_default_scopes_cover_discovery_and_history_for_public_and_private_channels():
    scopes = Settings(_env_file=None).slack_bot_scopes.split(",")
    assert scopes == ["channels:read", "groups:read", "channels:history", "groups:history"]
