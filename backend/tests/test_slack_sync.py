"""Stage 7C: Slack message ingestion.

Real FastAPI app + in-memory SQLite + fake Qdrant/embeddings (tests/_support.py).
Every Slack HTTP call is mocked; no real Slack workspace or credentials.
The background task is replaced by a recorder; tests run the runner explicitly.
"""

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

import importlib

slack_router = importlib.import_module("app.api.v1.slack.router")
from app.config.settings import Settings
from app.connectors import slack_normalizer as norm
from app.connectors.slack_client import SlackClient
from app.models.chunk import Chunk
from app.models.connector import Connector
from app.models.document import Document
from app.models.slack_channel_selection import SlackChannelSelection
from app.models.slack_installation import SlackInstallation
from app.models.slack_sync_run import SlackSyncRun
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.document_repository import DocumentRepository
from app.repositories.workspace_repository import WorkspaceRepository
from app.services.document_service import DocumentService
from app.services.slack_sync_runner import SlackSyncRunner
from app.vector_store import QdrantIntegrationError
from tests._support import harness  # noqa: F401 - pytest fixture
from tests.test_slack_channels import (  # noqa: F401
    BASE,
    BOT_TOKEN,
    TOKEN_B,
    ChannelSlack,
    _Resp,
    chan,
    connect_b,
    connected,
    put_selection,
    set_scopes,
    slack,
)
from tests.test_slack_oauth import _connect, _db_text_dump, _rows

ALL4 = "channels:read,groups:read,channels:history,groups:history"
NOW = time.time()


def ts(minutes_ago: float, seq: int = 0) -> str:
    return f"{NOW - minutes_ago * 60:.6f}"[:-1] + str(seq)


def msg(t, text, user="U1", **extra):
    return {"type": "message", "ts": t, "text": text, "user": user, **extra}


class SyncSlack(ChannelSlack):
    """ChannelSlack + conversations.history/replies + auth.test url, with scripted failures."""

    def __init__(self):
        super().__init__()
        self.oauth["scope"] = ALL4
        self.auth_test = {**self.auth_test, "url": "https://acme.slack.com/"}
        self.history = {}      # channel -> [message dicts, newest first]
        self.replies = {}      # (channel, ts) -> [parent, *replies] (oldest first)
        self.errors = {}       # (method, channel[, ts]) -> slack error code
        self.rate_limits = []  # queued Retry-After values answered with HTTP 429 (any method)
        self.page_cap = None

    def __call__(self, url, **kwargs):
        method = url.rsplit("/", 1)[-1]
        if method not in ("conversations.history", "conversations.replies"):
            return super().__call__(url, **kwargs)
        self.calls.append((method, kwargs))
        if self.rate_limits:
            return _Resp({"ok": False, "error": "ratelimited"}, 429, {"Retry-After": str(self.rate_limits.pop(0))})
        data = kwargs["data"]
        channel = data["channel"]
        key = (method, channel) if method == "conversations.history" else (method, channel, data["ts"])
        if key in self.errors or (method, channel) in self.errors:
            return _Resp({"ok": False, "error": self.errors.get(key) or self.errors[(method, channel)]})
        if method == "conversations.history":
            items = self.history.get(channel, [])
            items = [m for m in items if float(m["ts"]) > float(data.get("oldest", 0))]
        else:
            items = self.replies[(channel, data["ts"])]
        size = min(int(data["limit"]), self.page_cap or 10**6)
        start = int(data["cursor"]) if data.get("cursor") else 0
        page = items[start:start + size]
        more = str(start + size) if start + size < len(items) else ""
        return _Resp({"ok": True, "messages": page, "response_metadata": {"next_cursor": more}})

    def count(self, method):
        return sum(1 for m, _ in self.calls if m == method)


@pytest.fixture
def sl(monkeypatch, slack):  # noqa: F811
    fake = SyncSlack()
    monkeypatch.setattr("app.connectors.slack_client.requests.post", fake)
    return fake


@pytest.fixture(autouse=True)
def no_background(monkeypatch):
    launched = []

    async def fake_launch(run_id):
        launched.append(run_id)

    monkeypatch.setattr(slack_router, "run_sync_in_background", fake_launch)
    return launched


def setup(h, sl, channels=("C001",)):
    headers, params = connected(h, sl)
    assert put_selection(h, headers, h.workspace_a.id, list(channels)).status_code == 200
    return headers, params


def start(h, headers, workspace=None):
    return h.client.post(f"{BASE}/sync", json={"workspace_id": str((workspace or h.workspace_a).id)}, headers=headers)


def runner_for(h, session, **kw):
    docs = DocumentService(DocumentRepository(session), WorkspaceRepository(session), ChunkRepository(session), h.vector_store)
    sleeps = kw.pop("sleeps", [])

    async def fake_sleep(s):
        sleeps.append(s)

    return SlackSyncRunner(session, docs, kw.pop("settings", None), sleep=fake_sleep, **kw), sleeps


def execute(h, run_id, **kw):
    out = {}

    async def go():
        async with h.session_factory() as session:
            runner, out["sleeps"] = runner_for(h, session, **kw)
            await runner.execute(run_id)

    h.run(go())
    return out["sleeps"]


def sync(h, headers, **kw):
    r = start(h, headers)
    assert r.status_code == 202, r.text
    run_id = r.json()["id"]
    from uuid import UUID
    execute(h, UUID(run_id), **kw)
    return h.client.get(f"{BASE}/sync/status", params={"workspace_id": str(h.workspace_a.id)}, headers=headers).json()


def docs(h):
    return _rows(h, Document)


def slack_docs(h):
    return [d for d in docs(h) if d.connector_id is not None]


def by_source(h):
    return {d.source_id: d for d in slack_docs(h)}


def thread(ch, parent_ts, text, replies=()):
    """(history entry, replies list) for one thread."""
    entry = msg(parent_ts, text)
    if replies:
        entry.update(thread_ts=parent_ts, reply_count=len(replies), latest_reply=replies[-1]["ts"])
    return entry, ([{**entry}] + list(replies) if replies else [entry])


def add_thread(sl, ch, entry_replies):
    entry, rep = entry_replies
    sl.history.setdefault(ch, []).insert(0, entry)
    sl.history[ch].sort(key=lambda m: -float(m["ts"]))
    if len(rep) > 1:
        sl.replies[(ch, entry["ts"])] = rep


def chunk_meta(h, document):
    async def go():
        async with h.session_factory() as s:
            return await ChunkRepository(s).get_metadata_sample(document.id)

    return h.run(go())


# --------------------------------------------------------------------------- start / status API

def test_sync_requires_authentication(harness, sl):
    r = harness.client.post(f"{BASE}/sync", json={"workspace_id": str(harness.workspace_a.id)})
    assert r.status_code in (401, 403)
    assert harness.client.get(f"{BASE}/sync/status", params={"workspace_id": str(harness.workspace_a.id)}).status_code in (401, 403)


def test_sync_needs_a_connection_and_a_selection(harness, sl):
    headers = harness.headers(harness.user_a)
    assert start(harness, headers).status_code == 404
    _connect(harness, harness.user_a, harness.workspace_a)
    r = start(harness, headers)
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_CHANNELS_SELECTED"


def test_sync_is_scoped_to_the_callers_own_workspace(harness, sl):
    setup(harness, sl)
    other = harness.headers(harness.user_b)
    assert start(harness, other, harness.workspace_a).status_code == 404
    assert harness.client.get(f"{BASE}/sync/status", params={"workspace_id": str(harness.workspace_a.id)}, headers=other).status_code == 404
    assert _rows(harness, SlackSyncRun) == []


def test_sync_ignores_a_client_supplied_token_or_connector(harness, sl, no_background):
    headers, _ = setup(harness, sl)
    r = harness.client.post(
        f"{BASE}/sync",
        json={"workspace_id": str(harness.workspace_a.id), "bot_token": "xoxb-evil", "connector_id": "x", "installation_id": "y"},
        headers=headers,
    )
    assert r.status_code == 202 and "xoxb-evil" not in r.text
    assert len(no_background) == 1


def test_start_queues_one_run_and_rejects_a_second_while_active(harness, sl, no_background):
    headers, _ = setup(harness, sl)
    first = start(harness, headers)
    assert first.status_code == 202 and first.json()["status"] == "queued" and first.json()["active"]
    second = start(harness, headers)
    assert second.status_code == 409 and second.json()["error"]["code"] == "SLACK_SYNC_ALREADY_RUNNING"
    assert len(no_background) == 1


def test_status_before_any_run(harness, sl):
    headers, params = setup(harness, sl)
    body = harness.client.get(f"{BASE}/sync/status", params=params, headers=headers).json()
    assert body == {"run": None, "documents_imported": 0, "selected_channel_count": 1}


# --------------------------------------------------------------------------- importing

def test_imports_threads_through_the_existing_pipeline(harness, sl):
    headers, _ = setup(harness, sl)
    a = ts(50)
    add_thread(sl, "C001", thread("C001", a, "Deploy plan for <@U2> see <https://x.io|runbook>", [msg(ts(40), "Looks good", user="U2")]))
    add_thread(sl, "C001", thread("C001", ts(30), "Standalone question"))
    body = sync(harness, headers)
    run = body["run"]
    assert run["status"] == "completed" and run["threads_added"] == 2 and body["documents_imported"] == 2
    d = by_source(harness)
    assert set(d) == {f"C001:{a}", f"C001:{ts(30)}"}
    doc = d[f"C001:{a}"]
    conn = _rows(harness, Connector)[0]
    assert doc.connector_id == conn.id and doc.workspace_id == harness.workspace_a.id
    assert doc.status.value == "Indexed"
    # existing chunk rows + vector points (DocumentService pipeline)
    assert _rows(harness, Chunk) and harness.vector_store.points_by_document.get(doc.id)
    meta = chunk_meta(harness, doc)
    assert meta["source_type"] == "slack" and meta["channel_id"] == "C001" and meta["channel_name"] == "general"
    assert meta["thread_ts"] == a and set(meta["slack_user_ids"]) == {"U1", "U2"}
    assert meta["connector_id"] == str(conn.id) and meta["permalink"].startswith("https://acme.slack.com/archives/C001/p")
    assert meta["slack_signature"].startswith("v1:")
    assert doc.filename.startswith("Slack #general")
    assert "Acme Inc" in open(doc.storage_path).read()


def test_pagination_and_empty_channels(harness, sl):
    headers, _ = setup(harness, sl, ["C001", "C002"])
    sl.page_cap = 2
    for i in range(5):
        add_thread(sl, "C001", thread("C001", ts(100 - i), f"msg {i}"))
    body = sync(harness, headers)
    assert body["run"]["threads_added"] == 5 and body["run"]["status"] == "completed"
    assert sl.count("conversations.history") >= 4  # 3 pages for C001 + 1 for empty C002
    results = {r["channel_id"]: r for r in body["run"]["channel_results"]}
    assert results["C002"]["status"] == "ok" and results["C002"]["threads_added"] == 0


def test_reply_pagination(harness, sl):
    headers, _ = setup(harness, sl)
    replies = [msg(ts(90 - i), f"r{i}", user="U3") for i in range(5)]
    add_thread(sl, "C001", thread("C001", ts(100), "root", replies))
    sl.page_cap = 2
    sync(harness, headers)
    assert sl.count("conversations.replies") == 3
    text = open(next(iter(by_source(harness).values())).storage_path).read()
    assert all(f"r{i}" in text for i in range(5)) and text.count("root") >= 1


def test_only_selected_channels_are_read(harness, sl):
    headers, _ = setup(harness, sl, ["C001"])
    add_thread(sl, "C001", thread("C001", ts(10), "in selected"))
    add_thread(sl, "C002", thread("C002", ts(10), "NOT selected"))
    sync(harness, headers)
    channels = {kw["data"]["channel"] for m, kw in sl.calls if m == "conversations.history"}
    assert channels == {"C001"}
    assert all(not k.startswith("C002") for k in by_source(harness))


def test_messages_outside_the_history_window_are_not_imported(harness, sl):
    headers, _ = setup(harness, sl)
    add_thread(sl, "C001", thread("C001", ts(60 * 24 * 100), "ancient"))
    add_thread(sl, "C001", thread("C001", ts(5), "recent"))
    body = sync(harness, headers)
    assert body["run"]["threads_added"] == 1


def test_per_channel_message_cap_marks_the_channel_partial(harness, sl):
    headers, _ = setup(harness, sl)
    for i in range(3):
        add_thread(sl, "C001", thread("C001", ts(20 - i), f"m{i}"))
    s = Settings.get_instance().model_copy(update={"slack_sync_max_messages_per_channel": 2})
    body = sync(harness, headers, settings=s)
    r = body["run"]["channel_results"][0]
    assert r["truncated"] and r["status"] == "partial" and body["run"]["threads_added"] == 2


def test_bot_deleted_empty_and_system_messages(harness, sl):
    headers, _ = setup(harness, sl)
    sl.history["C001"] = [
        msg(ts(1), "", user="U1"),
        msg(ts(2), "joined", subtype="channel_join"),
        {"type": "message", "ts": ts(3), "text": "build ok", "bot_id": "B1", "username": "ci-bot", "subtype": "bot_message"},
        msg(ts(4), "This message was deleted.", subtype="tombstone"),
        msg(ts(5), "real one"),
    ]
    body = sync(harness, headers)
    assert body["run"]["threads_added"] == 2 and body["run"]["threads_skipped"] == 3
    texts = " ".join(open(d.storage_path).read() for d in slack_docs(harness))
    assert "bot:ci-bot" in texts and "real one" in texts and "joined" not in texts


# --------------------------------------------------------------------------- repeated / incremental

def test_repeated_sync_does_not_duplicate_and_skips_unchanged(harness, sl):
    headers, _ = setup(harness, sl)
    add_thread(sl, "C001", thread("C001", ts(50), "hello", [msg(ts(40), "reply")]))
    sync(harness, headers)
    ids = {d.id for d in slack_docs(harness)}
    before = sl.count("conversations.replies")
    body = sync(harness, headers)
    assert body["run"]["threads_unchanged"] == 1 and body["run"]["threads_added"] == 0
    assert {d.id for d in slack_docs(harness)} == ids
    assert sl.count("conversations.replies") == before  # unchanged thread: no replies fetch
    chunk_docs = [c.document_id for c in _rows(harness, Chunk)]
    assert chunk_docs and set(chunk_docs) == ids  # re-run neither duplicated nor dropped chunks


def test_old_thread_receiving_a_new_reply_is_updated_in_place(harness, sl):
    headers, _ = setup(harness, sl)
    parent = ts(60 * 24 * 30)
    first = msg(ts(60 * 24 * 29), "first reply")
    add_thread(sl, "C001", thread("C001", parent, "old question", [first]))
    # newer, unrelated traffic moves the channel's high-water mark forward
    add_thread(sl, "C001", thread("C001", ts(500), "unrelated"))
    sync(harness, headers)
    doc = by_source(harness)[f"C001:{parent}"]
    old_text = open(doc.storage_path).read()
    assert "late answer" not in old_text

    late = msg(ts(2), "late answer", user="U9")
    sl.history["C001"] = [
        e if e["ts"] != parent else {**e, "reply_count": 2, "latest_reply": late["ts"]} for e in sl.history["C001"]
    ]
    sl.replies[("C001", parent)] = [sl.history["C001"][-1], first, late]
    body = sync(harness, headers)
    assert body["run"]["threads_updated"] == 1 and body["run"]["threads_added"] == 0
    docs_now = by_source(harness)
    assert docs_now[f"C001:{parent}"].id == doc.id and len(docs_now) == 2
    assert "late answer" in open(docs_now[f"C001:{parent}"].storage_path).read()
    assert "U9" in chunk_meta(harness, doc)["slack_user_ids"]


def test_standalone_message_that_later_gets_replies_keeps_its_identity(harness, sl):
    headers, _ = setup(harness, sl)
    t = ts(30)
    add_thread(sl, "C001", thread("C001", t, "lonely question"))
    sync(harness, headers)
    doc = by_source(harness)[f"C001:{t}"]
    reply = msg(ts(3), "an answer", user="U7")
    sl.history["C001"] = [{**sl.history["C001"][0], "thread_ts": t, "reply_count": 1, "latest_reply": reply["ts"]}]
    sl.replies[("C001", t)] = [sl.history["C001"][0], reply]
    sync(harness, headers)
    after = by_source(harness)
    assert list(after) == [f"C001:{t}"] and after[f"C001:{t}"].id == doc.id
    assert "an answer" in open(after[f"C001:{t}"].storage_path).read()


def test_edited_parent_is_reindexed(harness, sl):
    headers, _ = setup(harness, sl)
    t = ts(30)
    add_thread(sl, "C001", thread("C001", t, "typo"))
    sync(harness, headers)
    sl.history["C001"] = [msg(t, "fixed", edited={"user": "U1", "ts": ts(1)})]
    body = sync(harness, headers)
    assert body["run"]["threads_updated"] == 1
    assert "fixed" in open(next(iter(by_source(harness).values())).storage_path).read()


# --------------------------------------------------------------------------- failures

def test_bot_not_in_public_channel_gets_an_invite_message_and_does_not_join(harness, sl):
    headers, _ = setup(harness, sl, ["C001", "C002"])
    sl.errors[("conversations.history", "C001")] = "not_in_channel"
    add_thread(sl, "C002", thread("C002", ts(5), "fine"))
    body = sync(harness, headers)
    run = body["run"]
    results = {r["channel_id"]: r for r in run["channel_results"]}
    assert results["C001"]["code"] == "not_in_channel" and "Invite Lumora" in results["C001"]["message"]
    assert results["C002"]["status"] == "ok"
    assert run["status"] == "completed_with_errors" and run["threads_added"] == 1
    assert "conversations.join" not in [m for m, _ in sl.calls]
    assert set(by_source(harness)) == {f"C002:{ts(5)}"}


def test_failed_thread_does_not_invalidate_other_threads(harness, sl, monkeypatch):
    headers, _ = setup(harness, sl)
    bad, good = ts(20), ts(10)
    add_thread(sl, "C001", thread("C001", bad, "bad thread", [msg(ts(19), "x")]))
    add_thread(sl, "C001", thread("C001", good, "good thread"))
    sl.errors[("conversations.replies", "C001", bad)] = "internal_error"
    body = sync(harness, headers)
    run = body["run"]
    assert run["threads_failed"] == 1 and run["threads_added"] == 1
    assert set(by_source(harness)) == {f"C001:{good}"}
    # a later run (Slack recovered) imports the failed one
    del sl.errors[("conversations.replies", "C001", bad)]
    assert sync(harness, headers)["run"]["threads_added"] == 1


def test_ingestion_failure_in_one_thread_is_isolated(harness, sl, monkeypatch):
    headers, _ = setup(harness, sl)
    add_thread(sl, "C001", thread("C001", ts(20), "boom"))
    add_thread(sl, "C001", thread("C001", ts(10), "fine"))
    import app.services.document_service as ds

    real = ds.embed_texts

    async def flaky(texts, **kw):
        if any("boom" in t for t in texts):
            raise RuntimeError("embedding down")
        return await real(texts, **kw)

    monkeypatch.setattr(ds, "embed_texts", flaky)
    run = sync(harness, headers)["run"]
    assert run["threads_added"] + run["threads_failed"] == 2 and run["threads_failed"] == 1
    assert run["status"] == "completed_with_errors"


def test_missing_history_scope_for_private_channel(harness, sl):
    headers, _ = setup(harness, sl, ["C001"])
    sl.pages[BOT_TOKEN] = [[chan("C001", "general"), chan("C777", "secret", private=True)]]
    assert put_selection(harness, headers, harness.workspace_a.id, ["C001", "C777"]).status_code == 200
    set_scopes(harness, "channels:read,groups:read,channels:history")  # no groups:history
    add_thread(sl, "C001", thread("C001", ts(5), "public ok"))
    body = sync(harness, headers)
    r = {x["channel_id"]: x for x in body["run"]["channel_results"]}
    assert r["C777"]["code"] == "missing_scope" and r["C777"]["reauthorize"] and body["run"]["reauthorize"]
    assert r["C001"]["status"] == "ok"
    assert all(kw["data"]["channel"] != "C777" for m, kw in sl.calls if m == "conversations.history")


def test_status_reports_missing_history_scopes(harness, sl):
    headers, params = setup(harness, sl)
    set_scopes(harness, "channels:read,groups:read,channels:history")
    body = harness.client.get(f"{BASE}/status", params=params, headers=headers).json()
    assert body["missing_history_scopes"] == ["groups:history"]  # groups:read does not grant it


def test_all_channels_failing_fails_the_run(harness, sl):
    headers, _ = setup(harness, sl)
    sl.errors[("conversations.history", "C001")] = "channel_not_found"
    run = sync(harness, headers)["run"]
    assert run["status"] == "failed" and run["error_code"] == "all_channels_failed"
    assert run["channel_results"][0]["code"] == "channel_unavailable"


def test_revoked_token_fails_the_run_with_reauthorize(harness, sl):
    headers, _ = setup(harness, sl)
    sl.errors[("conversations.history", "C001")] = "token_revoked"
    run = sync(harness, headers)["run"]
    assert run["status"] == "failed" and run["error_code"] == "token_invalid" and run["reauthorize"]
    assert "revoked" in run["message"].lower()


def test_retry_after_is_honoured_and_the_import_continues(harness, sl):
    headers, _ = setup(harness, sl)
    add_thread(sl, "C001", thread("C001", ts(5), "hi"))
    sl.rate_limits = [7]
    r = start(harness, headers)
    from uuid import UUID
    sleeps = execute(harness, UUID(r.json()["id"]))
    assert sum(sleeps) >= 7 and sleeps[0] <= 7
    body = harness.client.get(f"{BASE}/sync/status", params={"workspace_id": str(harness.workspace_a.id)}, headers=headers).json()
    assert body["run"]["status"] == "completed" and body["run"]["threads_added"] == 1


def test_excessive_retry_after_gives_up_without_blocking(harness, sl):
    headers, _ = setup(harness, sl, ["C001", "C002"])
    add_thread(sl, "C002", thread("C002", ts(5), "hi"))
    sl.rate_limits = [100000]  # first history call (C001) is limited for far too long
    run = sync(harness, headers)["run"]
    results = {r["channel_id"]: r for r in run["channel_results"]}
    assert results["C001"]["code"] == "rate_limited" and results["C002"]["status"] == "ok"


def test_min_interval_between_slack_calls_is_configurable(harness, sl):
    headers, _ = setup(harness, sl)
    for i in range(3):
        add_thread(sl, "C001", thread("C001", ts(10 + i), f"m{i}"))
    s = Settings.get_instance().model_copy(update={"slack_api_min_interval_seconds": 60.0})
    from uuid import UUID
    r = start(harness, headers)
    clock = {"t": 1000.0}

    def mono():
        return clock["t"]

    async def go():
        async with harness.session_factory() as session:
            runner, sleeps = runner_for(harness, session, settings=s, monotonic=mono)

            async def sleep(secs):
                clock["t"] += secs
                sleeps.append(secs)

            runner._sleep = sleep
            await runner.execute(UUID(r.json()["id"]))
            return sleeps

    sleeps = harness.run(go())
    assert sum(sleeps) >= 60  # at least one paced gap between calls


# --------------------------------------------------------------------------- isolation

def test_two_users_import_into_their_own_workspaces_only(harness, sl):
    ha, _ = setup(harness, sl)
    hb, _ = connect_b(harness, sl)
    sl.pages[TOKEN_B] = [[chan("C900", "team-b-only")]]
    assert put_selection(harness, hb, harness.workspace_b.id, ["C900"]).status_code == 200
    add_thread(sl, "C001", thread("C001", ts(5), "A secret"))
    add_thread(sl, "C900", thread("C900", ts(5), "B secret"))
    sync(harness, ha)
    rb = start(harness, hb, harness.workspace_b)
    from uuid import UUID
    execute(harness, UUID(rb.json()["id"]))
    for d in slack_docs(harness):
        text = open(d.storage_path).read()
        if d.workspace_id == harness.workspace_a.id:
            assert "A secret" in text and "B secret" not in text and d.source_id.startswith("C001:")
        else:
            assert "B secret" in text and "A secret" not in text and d.source_id.startswith("C900:")
    # A cannot see B's run
    assert harness.client.get(f"{BASE}/sync/status", params={"workspace_id": str(harness.workspace_b.id)}, headers=ha).status_code == 404


def test_runner_refuses_a_run_whose_owner_no_longer_owns_the_installation(harness, sl):
    headers, _ = setup(harness, sl)
    add_thread(sl, "C001", thread("C001", ts(5), "x"))
    r = start(harness, headers)
    from uuid import UUID

    async def tamper():
        async with harness.session_factory() as s:
            await s.execute(update(SlackSyncRun).values(user_id=harness.user_b.id))
            await s.commit()

    harness.run(tamper())
    execute(harness, UUID(r.json()["id"]))
    assert slack_docs(harness) == []
    assert _rows(harness, SlackSyncRun)[0].error_code == "connection_not_found"


# --------------------------------------------------------------------------- interrupted runs

def test_stale_run_is_expired_and_a_new_import_can_start(harness, sl, no_background):
    headers, params = setup(harness, sl)
    first = start(harness, headers)
    assert start(harness, headers).status_code == 409

    async def age():
        async with harness.session_factory() as s:
            await s.execute(update(SlackSyncRun).values(status="running", heartbeat_at=datetime.now(timezone.utc) - timedelta(hours=1)))
            await s.commit()

    harness.run(age())
    st = harness.client.get(f"{BASE}/sync/status", params=params, headers=headers).json()
    assert st["run"]["status"] == "failed" and st["run"]["error_code"] == "interrupted" and not st["run"]["active"]
    again = start(harness, headers)
    assert again.status_code == 202 and again.json()["id"] != first.json()["id"]


def test_interrupted_import_resumes_without_duplicates(harness, sl, monkeypatch):
    headers, _ = setup(harness, sl)
    for i in range(4):
        add_thread(sl, "C001", thread("C001", ts(30 - i), f"t{i}"))
    import app.services.document_service as ds

    real = ds.embed_texts
    calls = {"n": 0}

    async def die_third(texts, **kw):
        calls["n"] += 1
        if calls["n"] == 3:
            raise KeyboardInterrupt  # process dies mid-run: not an Exception subclass

        return await real(texts, **kw)

    monkeypatch.setattr(ds, "embed_texts", die_third)
    r = start(harness, headers)
    from uuid import UUID
    with pytest.raises(KeyboardInterrupt):
        execute(harness, UUID(r.json()["id"]))
    monkeypatch.setattr(ds, "embed_texts", real)
    assert _rows(harness, SlackSyncRun)[0].status == "running"  # left behind by the "crash"

    async def age():
        async with harness.session_factory() as s:
            await s.execute(update(SlackSyncRun).values(heartbeat_at=datetime.now(timezone.utc) - timedelta(hours=1)))
            await s.commit()

    harness.run(age())
    body = sync(harness, headers)
    sources = [d.source_id for d in slack_docs(harness)]
    assert len(sources) == len(set(sources)) == 4
    assert body["run"]["status"] == "completed"
    assert all(d.status.value == "Indexed" for d in slack_docs(harness))


def test_a_cancelled_run_stops_and_is_not_overwritten(harness, sl):
    headers, _ = setup(harness, sl)
    for i in range(3):
        add_thread(sl, "C001", thread("C001", ts(30 - i), f"t{i}"))
    r = start(harness, headers)
    from uuid import UUID

    async def cancel():
        async with harness.session_factory() as s:
            await s.execute(update(SlackSyncRun).values(status="failed", error_code="disconnected"))
            await s.commit()

    harness.run(cancel())
    execute(harness, UUID(r.json()["id"]))
    assert slack_docs(harness) == []
    assert _rows(harness, SlackSyncRun)[0].error_code == "disconnected"


# --------------------------------------------------------------------------- cleanup

def seed_other_documents(h):
    """A manual upload and a document of another connector that must survive any Slack cleanup."""
    async def go():
        async with h.session_factory() as session:
            svc = DocumentService(DocumentRepository(session), WorkspaceRepository(session), ChunkRepository(session), h.vector_store)
            manual = await svc.upload_document(workspace_id=h.workspace_a.id, user_id=h.user_a.id, filename="manual.txt", content_type="text/plain", content=b"manual content")
            conn = Connector(workspace_id=h.workspace_a.id, type="github", connection_name="gh")
            session.add(conn)
            await session.commit()
            other = await svc.upload_document(
                workspace_id=h.workspace_a.id, user_id=h.user_a.id, filename="gh.txt", content_type="text/plain",
                content=b"github", connector_id=conn.id, source_id="C001:" + ts(5),  # even a look-alike id
            )
            await session.commit()
            return manual.id, other.id

    return h.run(go())


def test_deselecting_a_channel_removes_only_that_channels_documents(harness, sl):
    headers, _ = setup(harness, sl, ["C001", "C002"])
    add_thread(sl, "C001", thread("C001", ts(5), "keep me"))
    add_thread(sl, "C002", thread("C002", ts(5), "drop me"))
    sync(harness, headers)
    manual_id, other_id = seed_other_documents(harness)
    drop = next(d for d in slack_docs(harness) if d.source_id and d.source_id.startswith("C002:"))
    path, drop_id = drop.storage_path, drop.id
    assert harness.vector_store.points_by_document.get(drop_id)

    r = put_selection(harness, headers, harness.workspace_a.id, ["C001"])
    assert r.status_code == 200 and r.json()["removed_documents"] == 1 and not r.json()["cleanup_pending"]
    ids = {d.id for d in docs(harness)}
    assert drop_id not in ids and manual_id in ids and other_id in ids
    assert any(d.source_id.startswith("C001:") for d in slack_docs(harness) if d.source_id)
    import os
    assert not os.path.exists(path)
    assert drop_id not in harness.vector_store.points_by_document and drop_id in harness.vector_store.deleted_document_ids
    assert not [c for c in _rows(harness, Chunk) if c.document_id == drop_id]


def test_deselect_cleanup_failure_is_reported_and_self_heals_on_next_sync(harness, sl, monkeypatch):
    headers, _ = setup(harness, sl, ["C001", "C002"])
    add_thread(sl, "C002", thread("C002", ts(5), "drop me"))
    add_thread(sl, "C001", thread("C001", ts(5, 1), "keep"))
    sync(harness, headers)
    real = harness.vector_store.delete_document_chunks

    async def boom(document_id):
        raise QdrantIntegrationError("down")

    monkeypatch.setattr(harness.vector_store, "delete_document_chunks", boom)
    r = put_selection(harness, headers, harness.workspace_a.id, ["C001"])
    assert r.status_code == 200 and r.json()["cleanup_pending"] and r.json()["removed_documents"] == 0
    assert any(d.source_id.startswith("C002:") for d in slack_docs(harness))  # row kept so a retry can find it
    monkeypatch.setattr(harness.vector_store, "delete_document_chunks", real)
    run = sync(harness, headers)["run"]
    assert run["documents_deleted"] == 1
    assert not any(d.source_id.startswith("C002:") for d in slack_docs(harness))


def test_disconnect_deletes_all_imported_content_and_nothing_else(harness, sl):
    headers, _ = setup(harness, sl, ["C001", "C002"])
    add_thread(sl, "C001", thread("C001", ts(5), "one"))
    add_thread(sl, "C002", thread("C002", ts(6), "two"))
    sync(harness, headers)
    manual_id, other_id = seed_other_documents(harness)
    slack_conn = next(c for c in _rows(harness, Connector) if c.type == "slack")
    paths = [d.storage_path for d in slack_docs(harness) if d.connector_id == slack_conn.id]
    sids = [d.id for d in slack_docs(harness) if d.connector_id == slack_conn.id]
    assert len(sids) == 2
    r = harness.client.delete(f"{BASE}/{slack_conn.id}", headers=headers)
    assert r.status_code == 200
    remaining = {d.id for d in docs(harness)}
    assert remaining == {manual_id, other_id}
    import os
    assert not any(os.path.exists(p) for p in paths)
    assert all(i not in harness.vector_store.points_by_document for i in sids)
    assert _rows(harness, SlackInstallation) == [] and _rows(harness, SlackChannelSelection) == []


def test_disconnect_aborts_and_keeps_the_connection_when_vector_cleanup_fails(harness, sl, monkeypatch):
    headers, _ = setup(harness, sl)
    add_thread(sl, "C001", thread("C001", ts(5), "one"))
    sync(harness, headers)
    slack_conn = next(c for c in _rows(harness, Connector) if c.type == "slack")

    async def boom(document_id):
        raise QdrantIntegrationError("down")

    monkeypatch.setattr(harness.vector_store, "delete_document_chunks", boom)
    r = harness.client.delete(f"{BASE}/{slack_conn.id}", headers=headers)
    assert r.status_code == 503 and r.json()["error"]["code"] == "SLACK_CLEANUP_FAILED"
    assert len(_rows(harness, SlackInstallation)) == 1 and len(slack_docs(harness)) == 1
    assert "revoke" not in [m for m, _ in sl.calls[-1:]]


def test_disconnect_cancels_an_active_run(harness, sl, no_background):
    headers, _ = setup(harness, sl)
    start(harness, headers)
    slack_conn = next(c for c in _rows(harness, Connector) if c.type == "slack")
    assert harness.client.delete(f"{BASE}/{slack_conn.id}", headers=headers).status_code == 200
    assert _rows(harness, SlackSyncRun) == [] or _rows(harness, SlackSyncRun)[0].status == "failed"


def test_cleanup_never_touches_another_workspace_with_the_same_ids(harness, sl):
    ha, _ = setup(harness, sl)
    hb, _ = connect_b(harness, sl)
    sl.pages[TOKEN_B] = [[chan("C001", "general")]]  # same channel id in B's team
    assert put_selection(harness, hb, harness.workspace_b.id, ["C001"]).status_code == 200
    add_thread(sl, "C001", thread("C001", ts(5), "shared id"))
    sync(harness, ha)
    rb = start(harness, hb, harness.workspace_b)
    from uuid import UUID
    execute(harness, UUID(rb.json()["id"]))
    assert len(slack_docs(harness)) == 2
    assert put_selection(harness, ha, harness.workspace_a.id, []).status_code == 200
    left = slack_docs(harness)
    assert len(left) == 1 and left[0].workspace_id == harness.workspace_b.id


# --------------------------------------------------------------------------- secrets

def test_tokens_never_leak_into_responses_logs_or_run_rows(harness, sl, caplog):
    headers, _ = setup(harness, sl)
    add_thread(sl, "C001", thread("C001", ts(5), "hello"))
    sl.errors[("conversations.history", "C001")] = "something_weird"
    with caplog.at_level(logging.DEBUG):
        body = sync(harness, headers)
    blob = repr(body) + caplog.text + _db_text_dump(harness) + repr(
        [(r.error_code, r.channel_results) for r in _rows(harness, SlackSyncRun)]
    )
    assert BOT_TOKEN not in blob and "xoxb" not in blob
    assert body["run"]["channel_results"][0]["message"]  # fixed wording, not Slack's raw error
    assert "something_weird" not in repr(body)


# --------------------------------------------------------------------------- normalizer

def test_render_mrkdwn_handles_mentions_links_entities_and_control_chars():
    out = norm.render_mrkdwn("hi <@U123> in <#C1|dev> <!here> see <https://a.io/x|docs> &amp; <https://b.io> \x00ok")
    assert "@U123" in out and "#dev" in out and "@here" in out
    assert "docs (https://a.io/x)" in out and "https://b.io" in out and "& " in out and "\x00" not in out


def test_permalink_and_signature_and_importability():
    assert norm.build_permalink("https://acme.slack.com/", "C1", "1700000000.000100") == "https://acme.slack.com/archives/C1/p1700000000000100"
    assert norm.build_permalink(None, "C1", "1700000000.000100") is None
    assert norm.build_permalink("https://acme.slack.com/", "C1", "17.1", "16.1").endswith("?thread_ts=16.1&cid=C1")
