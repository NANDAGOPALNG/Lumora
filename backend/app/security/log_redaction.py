"""Keep OAuth authorization codes and state values out of access logs.

Slack redirects the browser to GET /api/v1/connectors/slack/callback?code=...&state=...
and uvicorn's access log records the full request line, query string
included. This filter rewrites those query values before the record is
emitted. (A proxy in front of the app, such as the hosting platform's edge,
keeps its own logs which this cannot reach.)
"""

import logging
import re

_SENSITIVE_PARAMS = re.compile(r"(?<=[?&])(code|state)=[^&\s\"]*")
_CALLBACK_MARKER = "/connectors/slack/callback"


def redact_oauth_params(text: str) -> str:
    if _CALLBACK_MARKER not in text:
        return text
    return _SENSITIVE_PARAMS.sub(r"\1=[REDACTED]", text)


class RedactOAuthParams(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_oauth_params(a) if isinstance(a, str) else a for a in record.args
            )
        if isinstance(record.msg, str):
            record.msg = redact_oauth_params(record.msg)
        return True


def install_log_redaction() -> None:
    for name in ("uvicorn.access", "uvicorn.error", "uvicorn"):
        target = logging.getLogger(name)
        if not any(isinstance(f, RedactOAuthParams) for f in target.filters):
            target.addFilter(RedactOAuthParams())
