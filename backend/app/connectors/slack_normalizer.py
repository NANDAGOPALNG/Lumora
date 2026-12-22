"""Turns Slack threads into plain Markdown documents for the existing ingestion
pipeline (Stage 7C). Pure functions: no I/O, no Slack calls, no secrets.

One thread (a parent message plus its replies) becomes one document, and a
standalone message is simply a thread of one. The document header keeps the
context a citation needs (workspace, channel, thread time, permalink); each
message line keeps its time and Slack user ID. Names are never invented: only
IDs Slack returned (or a bot's own name) appear.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence

from app.connectors.slack_client import SlackMessage

# Bump when the rendered format changes so existing threads are re-rendered.
RENDER_VERSION = "v1"

# System/housekeeping messages that are not conversation content.
_SKIPPED_SUBTYPES = frozenset(
    {
        "channel_join", "channel_leave", "channel_topic", "channel_purpose", "channel_name",
        "channel_archive", "channel_unarchive", "group_join", "group_leave", "group_topic",
        "group_purpose", "group_name", "group_archive", "group_unarchive", "pinned_item",
        "unpinned_item", "tombstone", "message_deleted", "reminder_add",
    }
)

_USER_MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|([^>]*))?>")
_CHANNEL_MENTION = re.compile(r"<#([A-Z0-9]+)(?:\|([^>]*))?>")
_SPECIAL = re.compile(r"<!(here|channel|everyone)(?:\|[^>]*)?>")
_SUBTEAM = re.compile(r"<!subteam\^[A-Z0-9]+(?:\|([^>]*))?>")
_DATE = re.compile(r"<!date\^\d+\^[^|>]*(?:\|([^>]*))?>")
_LINK = re.compile(r"<((?:https?|mailto):[^|>]+)(?:\|([^>]*))?>")
_OTHER_ANGLE = re.compile(r"<!([^>|]+)(?:\|([^>]*))?>")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_BAD_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')


def render_mrkdwn(text: str) -> str:
    """Slack mrkdwn to readable plain text. Mentions keep the ID (or the label
    Slack supplied); links keep both label and URL."""
    if not text:
        return ""
    out = _CONTROL.sub("", text)
    out = _USER_MENTION.sub(lambda m: f"@{m.group(2) or m.group(1)}", out)
    out = _CHANNEL_MENTION.sub(lambda m: f"#{m.group(2) or m.group(1)}", out)
    out = _SPECIAL.sub(lambda m: f"@{m.group(1)}", out)
    out = _SUBTEAM.sub(lambda m: m.group(1) or "@user-group", out)
    out = _DATE.sub(lambda m: m.group(1) or "", out)

    def link(m: "re.Match[str]") -> str:
        url, label = m.group(1), m.group(2)
        if url.startswith("mailto:"):
            url = url[len("mailto:"):]
        return f"{label} ({url})" if label and label != url else url

    out = _LINK.sub(link, out)
    out = _OTHER_ANGLE.sub(lambda m: m.group(2) or m.group(1), out)
    # Slack escapes only these three in message text.
    out = out.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return out.strip()


def format_ts(ts: str) -> str:
    try:
        moment = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return "unknown time"
    return moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def build_permalink(workspace_url: Optional[str], channel_id: str, ts: str, thread_ts: Optional[str] = None) -> Optional[str]:
    """Slack's documented permalink shape; None if the workspace URL is unknown."""
    if not workspace_url:
        return None
    link = f"{workspace_url.rstrip('/')}/archives/{channel_id}/p{ts.replace('.', '')}"
    if thread_ts and thread_ts != ts:
        link += f"?thread_ts={thread_ts}&cid={channel_id}"
    return link


def thread_signature(parent: SlackMessage) -> str:
    """Change signal for a thread, taken from its parent as returned by
    conversations.history: reply count, newest reply and last edit. Equal
    signatures mean there is nothing new to fetch."""
    return f"{RENDER_VERSION}:{parent.reply_count}:{parent.latest_reply or ''}:{parent.edited_ts or ''}"


def is_importable(message: SlackMessage) -> bool:
    if message.subtype in _SKIPPED_SUBTYPES:
        return False
    return bool(render_mrkdwn(message.text))


def author_label(message: SlackMessage) -> str:
    if message.user:
        return message.user
    if message.bot_name:
        return f"bot:{message.bot_name}"
    return "unknown"


@dataclass(frozen=True)
class RenderedThread:
    thread_ts: str
    content: str  # Markdown, UTF-8
    filename: str
    message_ts: List[str]
    user_ids: List[str]
    message_count: int


def _filename(channel_name: str, thread_ts: str, first_text: str) -> str:
    day = format_ts(thread_ts)[:10]
    snippet = _BAD_FILENAME_CHARS.sub(" ", " ".join(first_text.split()))[:60].strip()
    base = f"Slack #{_BAD_FILENAME_CHARS.sub('', channel_name) or 'channel'} {day}"
    if snippet:
        base = f"{base} {snippet}"
    return f"{base.strip().rstrip('.')[:150]}.md"


def render_thread(
    *,
    workspace_name: str,
    channel_id: str,
    channel_name: str,
    thread_ts: str,
    messages: Sequence[SlackMessage],
    permalink: Optional[str],
) -> Optional[RenderedThread]:
    """One thread as a Markdown document, or None if it has no importable text.

    `messages` is the parent followed by its replies; duplicates (same ts)
    are dropped, so a message is never indexed twice."""
    seen: Dict[str, SlackMessage] = {}
    for message in messages:
        seen.setdefault(message.ts, message)
    ordered = sorted(seen.values(), key=lambda m: float(m.ts))
    kept = [m for m in ordered if is_importable(m)]
    if not kept:
        return None

    user_ids: List[str] = []
    for m in kept:
        if m.user and m.user not in user_ids:
            user_ids.append(m.user)

    lines = [
        f"# Slack thread in #{channel_name}",
        "",
        f"- Workspace: {workspace_name or 'Slack'}",
        f"- Channel: #{channel_name} ({channel_id})",
        f"- Thread started: {format_ts(thread_ts)} (ts {thread_ts})",
    ]
    if permalink:
        lines.append(f"- Permalink: {permalink}")
    if user_ids:
        lines.append(f"- Participants (Slack user IDs): {', '.join(user_ids)}")
    lines += ["", "## Messages", ""]
    for m in kept:
        reply = " (reply)" if m.ts != thread_ts else ""
        lines.append(f"[{format_ts(m.ts)}] {author_label(m)}{reply}: {render_mrkdwn(m.text)}")
        lines.append("")

    return RenderedThread(
        thread_ts=thread_ts,
        content="\n".join(lines).rstrip() + "\n",
        filename=_filename(channel_name, thread_ts, render_mrkdwn(kept[0].text)),
        message_ts=[m.ts for m in kept],
        user_ids=user_ids,
        message_count=len(kept),
    )
