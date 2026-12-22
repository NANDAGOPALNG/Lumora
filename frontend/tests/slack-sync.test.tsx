import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { SlackIntegrationCard } from "@/components/integrations/slack-integration-card";
import { createFakeBackend, slackRun, uuid, workspace } from "./fake-backend";
import { renderApp } from "./render-app";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() }, Toaster: () => null }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }));

const assign = vi.fn();
beforeEach(() => {
  assign.mockReset();
  vi.stubGlobal("location", { ...window.location, assign, pathname: "/integrations", href: "http://localhost/integrations" });
});
afterEach(() => vi.unstubAllGlobals());

const WS = uuid(1);
const connection = (extra: Record<string, unknown> = {}) => ({
  connector_id: uuid(50), team_id: "T1", team_name: "Acme Corp",
  scopes: ["channels:read", "groups:read", "channels:history", "groups:history"],
  connected_at: "2026-12-01T10:00:00+00:00", ...extra,
});

function setup(opts: { selected?: string[]; connectionExtra?: Record<string, unknown> } = {}) {
  const backend = createFakeBackend({ workspaces: [workspace(1, "Alpha")] });
  backend.state.slack[WS] = connection(opts.connectionExtra);
  backend.state.slackSelected[WS] = opts.selected ?? ["C001"];
  return { backend, ...renderApp(<SlackIntegrationCard />) };
}
const importButton = () => screen.getByRole("button", { name: /Import selected channels|Importing/ }) as HTMLButtonElement;
const SYNC = "/api/v1/connectors/slack/sync";

describe("Slack message import", () => {
  it("is disabled, with a hint, until a channel is selected", async () => {
    setup({ selected: [] });
    await screen.findByText("Import messages");
    expect(importButton().disabled).toBe(true);
    expect(screen.getByText("Select at least one channel to import.")).toBeTruthy();
    expect(await screen.findByText("No Slack threads imported yet")).toBeTruthy();
  });

  it("starts an import sending only the workspace id", async () => {
    const { backend } = setup();
    await screen.findByText("No Slack threads imported yet");
    fireEvent.click(importButton());
    await screen.findByText(/Waiting to start/);
    const calls = backend.callsTo("POST", SYNC);
    expect(calls).toHaveLength(1);
    expect(calls[0].body).toEqual({ workspace_id: WS }); // never a token, connector or channel list
    expect(importButton().disabled).toBe(true);
  });

  it("follows progress and shows the result and the imported thread count", async () => {
    const { backend } = setup({ selected: ["C001", "C002"] });
    let reads = 0;
    backend.state.slackRunTick = (ws, run) => {
      reads += 1;
      if (reads === 2) Object.assign(run, { status: "running", channels_completed: 1, threads_added: 3 });
      if (reads >= 3) {
        Object.assign(run, { status: "completed", active: false, channels_completed: 2, threads_added: 5, threads_updated: 1 });
        backend.state.slackImported[ws] = 6;
      }
    };
    await screen.findByText("No Slack threads imported yet");
    fireEvent.click(importButton());
    expect(await screen.findByText(/1 of 2 channels/, undefined, { timeout: 5000 })).toBeTruthy();
    expect(await screen.findByText(/Import finished: 5 new threads · 1 updated/, undefined, { timeout: 5000 })).toBeTruthy();
    expect(screen.getByText("6 Slack threads imported")).toBeTruthy();
    expect(importButton().disabled).toBe(false);
  }, 15000);

  it("shows an in-progress run found on load and keeps the button disabled", async () => {
    const backend = createFakeBackend({ workspaces: [workspace(1, "Alpha")] });
    backend.state.slack[WS] = connection();
    backend.state.slackSelected[WS] = ["C001"];
    backend.state.slackRun[WS] = slackRun({ status: "running", active: true, channels_total: 4, channels_completed: 1, threads_added: 2 });
    renderApp(<SlackIntegrationCard />);
    expect(await screen.findByText(/1 of 4 channels/)).toBeTruthy();
    expect(importButton().disabled).toBe(true);
  });

  it("explains channels the bot hasn't joined and offers a retry that starts a new run", async () => {
    const { backend } = setup({ selected: ["C001", "C002"] });
    backend.state.slackRun[WS] = slackRun({
      status: "completed_with_errors", channels_total: 2, channels_completed: 1, channels_failed: 1, threads_added: 2,
      channel_results: [
        { channel_id: "C001", name: "general", status: "failed", code: "not_in_channel", reauthorize: false, threads_added: 0, threads_updated: 0, threads_unchanged: 0, threads_skipped: 0, threads_failed: 0, truncated: false,
          message: "Lumora isn’t in this channel. Invite Lumora to it in Slack, then import again." },
        { channel_id: "C002", name: "random", status: "ok", code: null, message: null, reauthorize: false, threads_added: 2, threads_updated: 0, threads_unchanged: 0, threads_skipped: 0, threads_failed: 0, truncated: false },
      ],
    });
    await screen.findByText(/Import finished with problems: 2 new threads/);
    expect(screen.getByText("#general")).toBeTruthy();
    expect(screen.getByText(/Invite Lumora to it in Slack/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Retry import" }));
    await screen.findByText(/Waiting to start/);
    expect(backend.callsTo("POST", SYNC)).toHaveLength(1);
  });

  it("shows a failed run with the server's fixed message and a reauthorize action", async () => {
    const { backend } = setup();
    backend.state.slackRun[WS] = slackRun({
      status: "failed", error_code: "token_invalid", reauthorize: true,
      message: "Slack access was revoked or has expired. Reconnect Slack to continue.",
    });
    expect((await screen.findByRole("alert")).textContent).toMatch(/revoked or has expired/);
    expect(screen.queryByRole("button", { name: "Retry import" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Reauthorize Slack" }));
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(1));
    expect(assign.mock.calls[0][0]).toMatch(/^https:\/\/slack\.com\/oauth\/v2\/authorize\?/);
  });

  it("requires reauthorization before importing when history scopes are missing", async () => {
    const { backend } = setup({ connectionExtra: { missing_history_scopes: ["groups:history"] } });
    await screen.findByText(/permission to read channel messages/);
    expect(importButton().disabled).toBe(true);
    fireEvent.click(screen.getAllByRole("button", { name: "Reauthorize Slack" })[0]);
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(1));
    expect(backend.callsTo("POST", SYNC)).toHaveLength(0);
  });

  it.each([
    ["SLACK_SYNC_ALREADY_RUNNING", 409, "An import is already running."],
    ["NO_CHANNELS_SELECTED", 409, "Select at least one channel to import."],
    ["SLACK_TOKEN_INVALID", 409, "Slack access is unusable. Reconnect Slack to continue."],
  ])("maps the %s start error to a clear message", async (code, status, message) => {
    const { backend } = setup();
    backend.state.slackSyncStartError = { status, code, message: "internal wording that must not be shown" };
    await screen.findByText("No Slack threads imported yet");
    fireEvent.click(importButton());
    const alert = await screen.findByText(message);
    expect(alert.closest("[role=alert]")).toBeTruthy();
    expect(screen.queryByText(/internal wording/)).toBeNull();
  });

  it("surfaces a status load failure with a retry", async () => {
    const { backend } = setup();
    let fail = true;
    backend.state.override = (c) =>
      fail && c.path.endsWith("/slack/sync/status")
        ? new Response(JSON.stringify({ success: false, error: { code: "X", message: "boom" } }), { status: 500, headers: { "content-type": "application/json" } })
        : null;
    expect((await screen.findByText(/Couldn’t load the import status/)).closest("[role=alert]")).toBeTruthy();
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText("No Slack threads imported yet");
  });

  it("never puts a token in the cached sync data", async () => {
    const { backend, client } = setup();
    backend.state.slackRun[WS] = slackRun({ status: "completed", threads_added: 1 });
    await screen.findByText(/Import finished/);
    const cache = JSON.stringify(client.getQueryCache().getAll().map((q) => [q.queryKey, q.state.data]));
    expect(cache).not.toMatch(/xox[bpa]-|bot_token|access_token/);
  });
});
