"""CORS preflight regression tests (Stage 7B follow-up).

The Slack channel-selection endpoint is the app's first PUT route. CORSMiddleware
did not list PUT, so browsers' preflight got `400 Disallowed CORS method` and
the real request never left the browser. Origins stay explicit (no "*").
"""

import pytest

from tests._support import harness  # noqa: F401 - pytest fixture

URL = "/api/v1/connectors/slack/channels/selection"
FRONTEND = "http://localhost:3000"


def preflight(client, origin=FRONTEND, method="PUT", headers="authorization,content-type"):
    return client.options(
        URL,
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": headers,
        },
    )


def test_put_preflight_from_the_frontend_origin_succeeds(harness):
    r = preflight(harness.client)
    assert 200 <= r.status_code < 300
    assert r.headers["access-control-allow-origin"] == FRONTEND
    assert "PUT" in r.headers["access-control-allow-methods"]
    allowed = r.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed and "content-type" in allowed
    assert "access-control-allow-credentials" not in r.headers  # Bearer tokens, no cookies


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH", "DELETE"])
def test_other_methods_remain_allowed(harness, method):
    r = preflight(harness.client, method=method)
    assert 200 <= r.status_code < 300 and method in r.headers["access-control-allow-methods"]


def test_an_unlisted_origin_is_not_accepted(harness):
    r = preflight(harness.client, origin="https://evil.example")
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


def test_origin_is_echoed_never_wildcarded(harness):
    r = preflight(harness.client)
    assert r.headers["access-control-allow-origin"] != "*"


def test_a_method_not_in_the_allow_list_is_still_refused(harness):
    assert preflight(harness.client, method="TRACE").status_code == 400


def test_disallowed_request_headers_are_refused(harness):
    assert preflight(harness.client, headers="x-evil").status_code == 400


def test_the_actual_put_requires_authentication_and_returns_cors_headers(harness):
    body = {"workspace_id": str(harness.workspace_a.id), "channel_ids": []}
    r = harness.client.put(URL, json=body, headers={"Origin": FRONTEND})
    assert r.status_code == 401
    assert r.headers["access-control-allow-origin"] == FRONTEND


def test_authenticated_put_works_and_enforces_workspace_ownership(harness):
    headers = {**harness.headers(harness.user_a), "Origin": FRONTEND}
    own = harness.client.put(URL, json={"workspace_id": str(harness.workspace_b.id), "channel_ids": []}, headers=headers)
    assert own.status_code == 404  # another user's workspace is "not found"
    assert own.headers["access-control-allow-origin"] == FRONTEND
    # own workspace, but Slack isn't connected: reaches the service, still no data leak
    mine = harness.client.put(URL, json={"workspace_id": str(harness.workspace_a.id), "channel_ids": []}, headers=headers)
    assert mine.status_code == 404 and mine.json()["error"]["code"] == "SLACK_NOT_CONNECTED"
