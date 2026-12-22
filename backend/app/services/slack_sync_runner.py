"""Executes a Slack import run (Stage 7C).

Runs as an in-process background task (started after the API response) with
its own database session. The `slack_sync_runs` row is both the job record
and the lock: every save also writes a heartbeat, and a run that is no longer
`running` (cancelled by a disconnect, or declared interrupted because its
process died) makes the task stop at its next save.

Reads only the channels in `slack_channel_selections`, only parent messages
inside the configured history window, and re-checks every thread's change
signature on each run, so a reply added long after a thread was first
imported is picked up while the parent is still inside the window. Documents
are created and updated only through DocumentService (same parse, chunk,
embed, PostgreSQL and Qdrant path as every other source), keyed by
source_id "<channel_id>:<thread_ts>" so repeated runs update in place.

Failures are isolated: a thread that fails is counted and the channel
continues; a channel that fails is recorded and the next one runs. Only a
revoked token, a lost connection, the time limit or a cancellation stops the run.
Nothing logged or stored here contains a token or message text.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import Settings
from app.connectors.slack_client import (
    SlackAPIError,
    SlackClient,
    SlackMessage,
    SlackRateLimitedError,
)
from app.connectors.slack_normalizer import (
    build_permalink,
    render_thread,
    thread_signature,
)
from app.models.document import Document, DocumentStatus
from app.models.slack_channel_selection import SlackChannelSelection
from app.models.slack_sync_run import (
    STATUS_COMPLETED,
    STATUS_COMPLETED_WITH_ERRORS,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    SlackSyncRun,
)
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.document_repository import DocumentRepository
from app.repositories.slack_channel_selection_repository import SlackChannelSelectionRepository
from app.repositories.slack_installation_repository import SlackInstallationRepository
from app.repositories.slack_sync_run_repository import SlackSyncRunRepository
from app.repositories.workspace_repository import WorkspaceRepository
from app.security.token_crypto import CredentialCryptoError
from app.services.document_service import (
    DocumentService,
    FileTooLargeError,
    IngestionFailedError,
    UnsupportedFileTypeError,
)
from app.services.slack_oauth_service import SlackNotConfiguredError, SlackOAuthService
from app.services.slack_sync_service import SlackContentCleanup, make_source_id
from app.storage.base import StorageError
from app.storage.factory import get_storage_for_path

logger = logging.getLogger(__name__)

# Slack error codes meaning the token itself no longer works (stops the run).
_TOKEN_CODES = frozenset({"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive"})
# Per-channel codes shown to the user (fixed vocabulary; see schemas/slack.py).
_CHANNEL_CODES = {
    "not_in_channel": "not_in_channel",
    "channel_not_found": "channel_unavailable",
    "is_archived": "channel_unavailable",
    "missing_scope": "missing_scope",
    "access_denied": "channel_unavailable",
    "ratelimited": "rate_limited",
}


class _RunStopped(Exception):
    """The run was cancelled/expired elsewhere, or hit its time limit."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _TokenRejected(Exception):
    pass


class _ChannelFailed(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class _Stats:
    channels_completed: int = 0
    channels_failed: int = 0
    threads_added: int = 0
    threads_updated: int = 0
    threads_unchanged: int = 0
    threads_skipped: int = 0
    threads_failed: int = 0
    messages_seen: int = 0
    documents_deleted: int = 0
    results: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class _ChannelStats:
    threads_added: int = 0
    threads_updated: int = 0
    threads_unchanged: int = 0
    threads_skipped: int = 0
    threads_failed: int = 0
    truncated: bool = False


class SlackSyncRunner:
    def __init__(
        self,
        session: AsyncSession,
        document_service: DocumentService,
        settings: Optional[Settings] = None,
        client: Optional[SlackClient] = None,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self.session = session
        self.documents = document_service
        self.settings = settings or Settings.get_instance()
        self._oauth = SlackOAuthService(session, self.settings, client)
        self._client: SlackClient = self._oauth.slack_client()
        self.runs = SlackSyncRunRepository(session)
        self.selections = SlackChannelSelectionRepository(session)
        self.installations = SlackInstallationRepository(session)
        self.workspaces = WorkspaceRepository(session)
        self._sleep, self._monotonic, self._now = sleep, monotonic, now
        self._cleanup = SlackContentCleanup(document_service)
        self._chunks = ChunkRepository(session)

        self._run_id: Optional[UUID] = None
        self._started = 0.0
        self._last_call = 0.0
        self._stats = _Stats()
        self._total = 0
        self._all_channels: List[tuple] = []

    # ------------------------------------------------------------------ entry

    async def execute(self, run_id: UUID) -> None:
        run = await self.runs.get(run_id)
        if run is None or run.status != STATUS_QUEUED:
            return
        self._run_id = run_id
        started = await self.session.execute(
            update(SlackSyncRun)
            .where(SlackSyncRun.id == run_id, SlackSyncRun.status == STATUS_QUEUED)
            .values(status=STATUS_RUNNING, started_at=self._now(), heartbeat_at=self._now())
        )
        await self.session.commit()
        if not started.rowcount:
            return  # cancelled before it began
        self._started = self._monotonic()
        user_id, workspace_id, installation_id = run.user_id, run.workspace_id, run.installation_id

        try:
            await self._run(user_id, workspace_id, installation_id)
        except _RunStopped as stop:
            if stop.reason == "time_limit":
                await self._finish(None, error_code="time_limit", forced_partial=True)
            # else: cancelled/superseded elsewhere; the row already says so.
        except _TokenRejected:
            await self._finish(STATUS_FAILED, error_code="token_invalid")
        except Exception as exc:  # unexpected: record a generic failure, never the details
            logger.error("Slack sync failed unexpectedly: %s", type(exc).__name__)
            await self.session.rollback()
            await self._finish(STATUS_FAILED, error_code="internal_error")

    # ------------------------------------------------------------------- body

    async def _run(self, user_id: UUID, workspace_id: UUID, installation_id: UUID) -> None:
        # Ownership is re-verified with the same owner-scoped query the API uses.
        installation = await self.installations.get_by_workspace_owner(workspace_id, user_id)
        if installation is None or installation.id != installation_id:
            await self._finish(STATUS_FAILED, error_code="connection_not_found")
            return
        connector_id = installation.connector_id
        granted = {s.strip() for s in installation.scopes.split(",") if s.strip()}
        try:
            token = self._oauth.bot_token(installation)
        except (CredentialCryptoError, SlackNotConfiguredError):
            raise _TokenRejected() from None
        team_name = installation.team_name

        selections = await self.selections.list_for_installation(installation_id)
        self._total = len(selections)
        if not selections:
            await self._finish(STATUS_FAILED, error_code="no_channels_selected")
            return
        selected_ids = {s.channel_id for s in selections}
        self._all_channels = [(s.channel_id, s.name) for s in selections]

        # Self-healing: anything imported from a channel that is no longer
        # selected (e.g. an earlier cleanup could not reach Qdrant) goes now.
        removed = await self._cleanup.delete_documents(
            connector_id=connector_id, workspace_id=workspace_id, user_id=user_id,
            keep_channel_ids=selected_ids,
        )
        self._stats.documents_deleted += removed.deleted
        await self._save_progress()

        workspace_url: Optional[str] = None
        try:
            identity = await self._call(self._client.auth_test, token)
            workspace_url, team_name = identity.workspace_url, identity.team_name or team_name
        except SlackAPIError as exc:
            if exc.code in _TOKEN_CODES:
                raise _TokenRejected() from None
            logger.warning("Slack auth.test failed during sync: %s", exc.code)  # permalinks omitted

        existing = {
            d.source_id: d
            for d in await self.documents.document_repository.get_by_connector(connector_id)
            if d.source_id
        }

        for selection in selections:
            if not await self._still_selected(installation_id, selection.channel_id):
                continue  # deselected while this run was going: never import it
            ctx = dict(
                token=token, user_id=user_id, workspace_id=workspace_id, connector_id=connector_id,
                team_id=installation.team_id, team_name=team_name, workspace_url=workspace_url,
                granted=granted, existing=existing,
            )
            await self._sync_channel(selection, **ctx)

        await self._finish(None)

    async def _sync_channel(self, selection: SlackChannelSelection, **ctx: Any) -> None:
        cs = _ChannelStats()
        code: Optional[str] = None
        try:
            needed = "groups:history" if selection.is_private else "channels:history"
            if needed not in ctx["granted"]:
                raise _ChannelFailed("missing_scope")
            await self._import_channel(selection, cs, **ctx)
        except _ChannelFailed as failed:
            code = failed.code
        except _RunStopped as stop:
            if stop.reason == "time_limit":  # keep what this channel already imported
                self._record_channel(selection, cs, "time_limit")
            raise
        except SlackAPIError as exc:
            if exc.code in _TOKEN_CODES:
                raise _TokenRejected() from None
            code = _CHANNEL_CODES.get(exc.code, "slack_error")
            logger.warning("Slack channel import failed: %s", exc.code)

        self._record_channel(selection, cs, code)
        await self._save_progress()

    def _record_channel(self, selection: SlackChannelSelection, cs: _ChannelStats, code: Optional[str]) -> None:
        s = self._stats
        s.threads_added += cs.threads_added
        s.threads_updated += cs.threads_updated
        s.threads_unchanged += cs.threads_unchanged
        s.threads_skipped += cs.threads_skipped
        s.threads_failed += cs.threads_failed
        if code is not None:
            status = "failed"
            s.channels_failed += 1
        else:
            status = "partial" if (cs.threads_failed or cs.truncated) else "ok"
            s.channels_completed += 1
        s.results.append(
            {
                "channel_id": selection.channel_id, "name": selection.name, "status": status, "code": code,
                "threads_added": cs.threads_added, "threads_updated": cs.threads_updated,
                "threads_unchanged": cs.threads_unchanged, "threads_skipped": cs.threads_skipped,
                "threads_failed": cs.threads_failed, "truncated": cs.truncated,
            }
        )

    async def _import_channel(self, selection: SlackChannelSelection, cs: _ChannelStats, **ctx: Any) -> None:
        settings = self.settings
        oldest = f"{(self._now() - timedelta(days=settings.slack_sync_history_days)).timestamp():.6f}"
        cursor, parents_read, seen_threads = "", 0, set()
        while True:
            page = await self._call(
                self._client.conversation_history, ctx["token"], selection.channel_id,
                oldest=oldest, cursor=cursor, limit=settings.slack_history_page_size,
            )
            for message in page.messages:
                self._stats.messages_seen += 1
                if message.thread_ts and message.thread_ts != message.ts:
                    continue  # a reply broadcast to the channel: it belongs to its thread
                if message.ts in seen_threads:
                    continue
                if parents_read >= settings.slack_sync_max_messages_per_channel:
                    cs.truncated = True
                    return
                parents_read += 1
                seen_threads.add(message.ts)
                await self._process_thread(selection, message, cs, **ctx)
            cursor = page.next_cursor
            if not cursor:
                return

    async def _process_thread(
        self, selection: SlackChannelSelection, parent: SlackMessage, cs: _ChannelStats, **ctx: Any
    ) -> None:
        channel_id = selection.channel_id
        source_id = make_source_id(channel_id, parent.ts)
        signature = thread_signature(parent)
        existing: Dict[str, Document] = ctx["existing"]
        document = existing.get(source_id)
        try:
            if document is not None and document.status == DocumentStatus.INDEXED:
                stored = (await self._chunks.get_metadata_sample(document.id)) or {}
                if stored.get("slack_signature") == signature:
                    cs.threads_unchanged += 1
                    return

            messages = [parent]
            if parent.reply_count > 0:
                messages = await self._fetch_thread(ctx["token"], channel_id, parent)
            rendered = render_thread(
                workspace_name=ctx["team_name"], channel_id=channel_id, channel_name=selection.name,
                thread_ts=parent.ts, messages=messages,
                permalink=build_permalink(ctx["workspace_url"], channel_id, parent.ts),
            )
            if rendered is None:
                cs.threads_skipped += 1
                return

            extra = {
                "origin": "slack",
                "source_type": "slack",
                "connector_id": str(ctx["connector_id"]),
                "workspace_id": str(ctx["workspace_id"]),
                "slack_team_id": ctx["team_id"],
                "channel_id": channel_id,
                "channel_name": selection.name,
                "thread_ts": parent.ts,
                "message_timestamps": rendered.message_ts[:200],
                "slack_user_ids": rendered.user_ids[:100],
                "permalink": build_permalink(ctx["workspace_url"], channel_id, parent.ts),
                "slack_signature": signature,
            }
            await self._beat()
            added = await self._ingest(ctx, document, source_id, rendered, extra)
            if document is None:
                cs.threads_added += 1
            else:
                cs.threads_updated += 1
            if added is not None:
                existing[source_id] = added
            await self._beat()
        except (_RunStopped, _TokenRejected, _ChannelFailed):
            raise
        except SlackRateLimitedError:
            raise _ChannelFailed("rate_limited") from None
        except SlackAPIError as exc:
            if exc.code in _TOKEN_CODES or exc.code in ("not_in_channel", "missing_scope", "channel_not_found", "is_archived"):
                raise
            logger.warning("Slack thread import failed: %s", exc.code)
            cs.threads_failed += 1
        except (IngestionFailedError, UnsupportedFileTypeError, FileTooLargeError, StorageError) as exc:
            logger.warning("Slack thread ingestion failed: %s", type(exc).__name__)
            cs.threads_failed += 1

    async def _fetch_thread(self, token: str, channel_id: str, parent: SlackMessage) -> List[SlackMessage]:
        collected: Dict[str, SlackMessage] = {parent.ts: parent}
        cursor = ""
        limit = self.settings.slack_sync_max_replies_per_thread
        while True:
            page = await self._call(
                self._client.thread_replies, token, channel_id, parent.ts,
                cursor=cursor, limit=min(self.settings.slack_history_page_size, 1000),
            )
            for message in page.messages:
                if len(collected) >= limit + 1:
                    return list(collected.values())
                collected.setdefault(message.ts, message)
            cursor = page.next_cursor
            if not cursor:
                return list(collected.values())

    async def _ingest(self, ctx: Dict[str, Any], document: Optional[Document], source_id: str, rendered, extra: dict) -> Optional[Document]:
        """Create or update one thread's Document through DocumentService."""
        user_id = ctx["user_id"]
        content = rendered.content.encode("utf-8")
        created: Optional[Document] = None
        if document is None:
            response = await self.documents.upload_document(
                workspace_id=ctx["workspace_id"], user_id=user_id, filename=rendered.filename,
                content_type="text/markdown", content=content,
                connector_id=ctx["connector_id"], source_id=source_id,
            )
            if response is None:
                raise IngestionFailedError("workspace not found")
            document_id = response.id
            created = await self.documents.document_repository.get_by_id_and_workspace_owner(document_id, user_id)
        else:
            current = await self.documents.document_repository.get_by_id_and_workspace_owner(document.id, user_id)
            if current is None or current.connector_id != ctx["connector_id"]:
                raise IngestionFailedError("document not found")
            await get_storage_for_path(current.storage_path).save(current.storage_path, content)
            await self.documents.document_repository.update_for_owner(
                current.id, user_id, {"file_size": len(content), "filename": rendered.filename}
            )
            document_id = current.id
        await self.documents.reindex_document_for_user(document_id, user_id, extra_chunk_metadata=extra)
        return created or document

    # ------------------------------------------------- pacing / rate limiting

    async def _call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """One Slack call, paced and with Retry-After honoured (bounded)."""
        s = self.settings
        attempt = 0
        while True:
            await self._pace()
            try:
                return await asyncio.to_thread(fn, *args, **kwargs)
            except SlackRateLimitedError as exc:
                attempt += 1
                wait = exc.retry_after if exc.retry_after is not None else min(2 ** attempt, s.slack_rate_limit_max_wait_seconds)
                if attempt > s.slack_rate_limit_max_retries or wait > s.slack_rate_limit_max_wait_seconds:
                    raise
                await self._wait(wait)
            finally:
                self._last_call = self._monotonic()

    async def _pace(self) -> None:
        await self._beat()
        gap = self.settings.slack_api_min_interval_seconds
        if gap > 0 and self._last_call:
            remaining = gap - (self._monotonic() - self._last_call)
            if remaining > 0:
                await self._wait(remaining)

    async def _wait(self, seconds: float) -> None:
        """Sleep in slices, keeping the heartbeat fresh and honouring the time limit."""
        slice_ = max(1.0, min(30.0, self.settings.slack_sync_stale_after_seconds / 4))
        remaining = seconds
        while remaining > 0:
            step = min(slice_, remaining)
            await self._sleep(step)
            remaining -= step
            await self._beat()

    async def _beat(self) -> None:
        if self._monotonic() - self._started > self.settings.slack_sync_max_runtime_seconds:
            raise _RunStopped("time_limit")
        await self._save_progress()

    # ------------------------------------------------------------- bookkeeping

    async def _still_selected(self, installation_id: UUID, channel_id: str) -> bool:
        rows = await self.selections.list_for_installation(installation_id)
        return any(r.channel_id == channel_id for r in rows)

    def _progress_values(self) -> Dict[str, Any]:
        s = self._stats
        return dict(
            heartbeat_at=self._now(), channels_total=self._total,
            channels_completed=s.channels_completed, channels_failed=s.channels_failed,
            threads_added=s.threads_added, threads_updated=s.threads_updated,
            threads_unchanged=s.threads_unchanged, threads_skipped=s.threads_skipped,
            threads_failed=s.threads_failed, messages_seen=s.messages_seen,
            documents_deleted=s.documents_deleted, channel_results=list(s.results),
        )

    async def _save_progress(self) -> None:
        """Persist counters + heartbeat. Only while still `running`: if the
        run was cancelled or declared interrupted, stop immediately."""
        result = await self.session.execute(
            update(SlackSyncRun)
            .where(SlackSyncRun.id == self._run_id, SlackSyncRun.status == STATUS_RUNNING)
            .values(**self._progress_values())
        )
        await self.session.commit()
        if not result.rowcount:
            raise _RunStopped("superseded")

    async def _finish(self, status: Optional[str], *, error_code: Optional[str] = None, forced_partial: bool = False) -> None:
        s = self._stats
        if status is None:
            if self._total and s.channels_completed == 0:
                status, error_code = STATUS_FAILED, error_code or "all_channels_failed"
            elif forced_partial or s.channels_failed or s.threads_failed:
                status = STATUS_COMPLETED_WITH_ERRORS
            else:
                status = STATUS_COMPLETED
        if forced_partial:  # channels never reached are reported, not hidden
            done = {r["channel_id"] for r in s.results}
            for channel_id, name in self._all_channels:
                if channel_id not in done:
                    s.channels_failed += 1
                    s.results.append(
                        {"channel_id": channel_id, "name": name, "status": "failed", "code": "time_limit",
                         "threads_added": 0, "threads_updated": 0, "threads_unchanged": 0,
                         "threads_skipped": 0, "threads_failed": 0, "truncated": False}
                    )
        values = self._progress_values()
        values.update(status=status, error_code=error_code, finished_at=self._now())
        await self.session.execute(
            update(SlackSyncRun)
            .where(SlackSyncRun.id == self._run_id, SlackSyncRun.status == STATUS_RUNNING)
            .values(**values)
        )
        await self.session.commit()


# --------------------------------------------------------------------- launch

async def get_session_factory():
    """The process-wide session factory (patched in tests)."""
    from app.database.session import _get_session_factory

    return await _get_session_factory()


def get_vector_store_for_background():
    """The same Qdrant store the API uses (patched in tests)."""
    from app.api.v1.document.router import get_vector_store

    return get_vector_store()


async def run_sync_in_background(run_id: UUID) -> None:
    """Entry point scheduled by the API after it has recorded the run."""
    try:
        factory = await get_session_factory()
        async with factory() as session:
            documents = DocumentService(
                DocumentRepository(session), WorkspaceRepository(session),
                ChunkRepository(session), get_vector_store_for_background(),
            )
            await SlackSyncRunner(session, documents).execute(run_id)
    except Exception as exc:  # the task has no caller: never raise, never log details
        logger.error("Slack sync task crashed: %s", type(exc).__name__)
