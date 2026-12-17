import { describe, expect, it } from "vitest";
import { disconnectSlack, getSlackStatus, startSlackAuthorization } from "@/lib/api/slack";
import { isSlackAuthorizationUrl, parseSlackCallback, describeSlackFailure } from "@/lib/slack";
import { setAccessToken } from "@/lib/auth/session";
import { createFakeBackend, uuid, workspace } from "./fake-backend";

const seed = () => ({ workspaces: [workspace(1, "Alpha"), workspace(2, "Beta", "someone-else")] });

describe("Slack API client", () => {
  it("authorizes with the Bearer token and only a workspace id", async () => {
    setAccessToken("token-ada");
    const backend = createFakeBackend(seed());
    const res = await startSlackAuthorization(uuid(1));
    const [call] = backend.callsTo("POST", "/api/v1/connectors/slack/authorize");
    expect(call.authorization).toBe("Bearer token-ada");
    expect(call.body).toEqual({ workspace_id: uuid(1) });
    expect(isSlackAuthorizationUrl(res.authorization_url)).toBe(true);
  });

  it("treats another user's workspace as not found", async () => {
    setAccessToken("token-ada");
    createFakeBackend(seed());
    await expect(startSlackAuthorization(uuid(2))).rejects.toMatchObject({ status: 404 });
    await expect(getSlackStatus(uuid(2))).rejects.toMatchObject({ status: 404 });
  });

  it("reports status, then disconnects", async () => {
    setAccessToken("token-ada");
    const backend = createFakeBackend(seed());
    backend.state.slack[uuid(1)] = {
      connector_id: uuid(50), team_id: "T1", team_name: "Acme", scopes: ["channels:read"], connected_at: "2026-12-01T10:00:00+00:00",
    };
    expect(await getSlackStatus(uuid(1))).toMatchObject({ connected: true, team_name: "Acme" });
    expect(await disconnectSlack(uuid(50))).toEqual({ disconnected: true, token_revoked: true });
    expect(await getSlackStatus(uuid(1))).toMatchObject({ connected: false });
  });
});

describe("isSlackAuthorizationUrl", () => {
  it.each([
    ["https://slack.com/oauth/v2/authorize?x=1", true],
    ["http://slack.com/oauth/v2/authorize", false],
    ["https://evil.com/oauth/v2/authorize", false],
    ["https://slack.com.evil.com/oauth/v2/authorize", false],
    ["https://slack.com/other", false],
    ["javascript:alert(1)", false],
    ["not a url", false],
  ])("%s -> %s", (url, ok) => expect(isSlackAuthorizationUrl(url)).toBe(ok));
});

describe("parseSlackCallback", () => {
  it("parses outcomes and ignores everything else", () => {
    expect(parseSlackCallback("?slack=connected&workspace_id=" + uuid(1))).toEqual({ kind: "connected", workspaceId: uuid(1) });
    expect(parseSlackCallback("?slack=denied")).toEqual({ kind: "denied", workspaceId: null });
    expect(parseSlackCallback("?slack=error&reason=invalid_state")).toMatchObject({ kind: "error", reason: "invalid_state" });
    expect(parseSlackCallback("?slack=error&reason=<script>")).toMatchObject({ reason: "unknown" });
    expect(parseSlackCallback("?slack=connected&workspace_id=nope")).toEqual({ kind: "connected", workspaceId: null });
    expect(parseSlackCallback("?slack=bogus")).toBeNull();
    expect(parseSlackCallback("")).toBeNull();
  });
  it("describes unknown reasons generically", () => {
    expect(describeSlackFailure("whatever")).toMatch(/Couldn’t connect Slack/);
  });
});
