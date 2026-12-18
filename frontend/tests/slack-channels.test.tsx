import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { toast } from "sonner";
import { SlackIntegrationCard } from "@/components/integrations/slack-integration-card";
import { apiError, USER } from "./helpers";
import { createFakeBackend, uuid, workspace } from "./fake-backend";
import { deferred, dialog } from "./ui-helpers";
import { renderApp } from "./render-app";
import type { SlackChannel } from "@/types/api";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() }, Toaster: () => null }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }));

const assign = vi.fn();
beforeEach(() => {
  assign.mockReset();
  vi.mocked(toast.success).mockReset();
  vi.stubGlobal("location", { ...window.location, assign, pathname: "/integrations", href: "http://localhost/integrations" });
});
afterEach(() => vi.unstubAllGlobals());

const channel = (id: string, name: string, extra: Partial<SlackChannel> = {}): SlackChannel => ({
  id, name, is_private: false, topic: "", purpose: "", num_members: 5, is_member: true, selected: false, ...extra,
});
const CHANNELS = () => [
  channel("C001", "general", { topic: "Company-wide news", num_members: 120 }),
  channel("C002", "random"),
  channel("G003", "secret-plans", { is_private: true, purpose: "Leadership only", num_members: 1 }),
];
const WS = uuid(1);
const connection = (extra: Record<string, unknown> = {}) => ({
  connector_id: uuid(50), team_id: "T1", team_name: "Acme Corp", scopes: ["channels:read", "groups:read"],
  connected_at: "2026-12-01T10:00:00+00:00", ...extra,
});

function setup(opts: { connected?: boolean; channels?: SlackChannel[]; saved?: string[]; connectionExtra?: Record<string, unknown> } = {}) {
  const backend = createFakeBackend({ workspaces: [workspace(1, "Alpha")] });
  if (opts.connected !== false) backend.state.slack[WS] = connection(opts.connectionExtra);
  backend.state.slackChannels[WS] = opts.channels ?? CHANNELS();
  backend.state.slackSelected[WS] = opts.saved ?? [];
  const view = renderApp(<SlackIntegrationCard />);
  return { backend, ...view };
}

async function openDialog() {
  fireEvent.click(await screen.findByRole("button", { name: "Manage channels" }));
  const d = await dialog();
  await within(d).findByRole("list", { name: "Slack channels" });
  return d;
}
const box = (d: HTMLElement, name: string) => within(d).getByRole("checkbox", { name }) as HTMLInputElement;
const putCalls = (b: ReturnType<typeof createFakeBackend>) => b.callsTo("PUT", "/api/v1/connectors/slack/channels/selection");

describe("card entry point", () => {
  it("offers Manage channels only while connected and shows the saved count without calling Slack", async () => {
    const { backend } = setup({ saved: ["C001", "C002"] });
    await screen.findByText("Acme Corp");
    expect(screen.getByRole("button", { name: "Manage channels" })).toBeTruthy();
    expect(screen.getByText("2 channels selected")).toBeTruthy();
    expect(backend.callsTo("GET", "/api/v1/connectors/slack/channels")).toHaveLength(0);
  });

  it("says when nothing is selected, and never claims messages were imported", async () => {
    setup();
    await screen.findByText("No channels selected yet");
    expect(screen.getByText("No messages imported")).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/channels and messages aren’t imported yet|coming later/i);
  });

  it("has no Manage channels button when Slack is not connected", async () => {
    setup({ connected: false });
    await screen.findByText("Slack isn’t connected");
    expect(screen.queryByRole("button", { name: "Manage channels" })).toBeNull();
  });
});

describe("channel list", () => {
  it("shows a loading state, then names, public/private indicators and topic or purpose", async () => {
    const { backend } = setup();
    const gate = deferred();
    backend.state.slackChannelsGate = () => gate.promise;
    await screen.findByText("Acme Corp");
    fireEvent.click(screen.getByRole("button", { name: "Manage channels" }));
    expect(await screen.findByLabelText("Loading Slack channels")).toBeTruthy();
    gate.resolve();
    const d = await dialog();
    await within(d).findByRole("list", { name: "Slack channels" });
    expect(within(d).queryByLabelText("Loading Slack channels")).toBeNull();
    const items = within(d).getAllByRole("listitem");
    expect(items).toHaveLength(3);
    expect(within(items[0]).getByText("Public")).toBeTruthy();
    expect(within(items[0]).getByText("Company-wide news")).toBeTruthy();
    expect(within(items[0]).getByText("120 members")).toBeTruthy();
    expect(within(items[2]).getByText("Private")).toBeTruthy();
    expect(within(items[2]).getByText("Leadership only")).toBeTruthy();
    expect(within(items[2]).getByText("1 member")).toBeTruthy();
    expect(d.textContent).toMatch(/no messages are imported yet/);
  });

  it("checks previously saved channels and counts them", async () => {
    setup({ saved: ["C002"] });
    const d = await openDialog();
    expect(box(d, "random").checked).toBe(true);
    expect(box(d, "general").checked).toBe(false);
    expect(within(d).getByText("1 of 3 selected")).toBeTruthy();
    expect((within(d).getByRole("button", { name: "Save selection" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("searches by name, topic and purpose, and reports no matches", async () => {
    setup();
    const d = await openDialog();
    const search = within(d).getByLabelText("Search channels");
    fireEvent.change(search, { target: { value: "RAND" } });
    expect(within(d).getAllByRole("listitem")).toHaveLength(1);
    fireEvent.change(search, { target: { value: "leadership" } });
    expect(within(d).getByRole("checkbox", { name: "secret-plans" })).toBeTruthy();
    fireEvent.change(search, { target: { value: "company-wide" } });
    expect(within(d).getByRole("checkbox", { name: "general" })).toBeTruthy();
    fireEvent.change(search, { target: { value: "zzz" } });
    expect(within(d).getByText("No channels match “zzz”.")).toBeTruthy();
  });

  it("selects several channels and supports select all / clear, acting on matches while searching", async () => {
    setup();
    const d = await openDialog();
    fireEvent.click(box(d, "general"));
    fireEvent.click(box(d, "random"));
    expect(within(d).getByText("2 of 3 selected")).toBeTruthy();
    fireEvent.click(box(d, "random")); // deselect again
    expect(within(d).getByText("1 of 3 selected")).toBeTruthy();
    fireEvent.click(within(d).getByRole("button", { name: "Clear selection" }));
    expect(within(d).getByText("0 of 3 selected")).toBeTruthy();
    fireEvent.click(within(d).getByRole("button", { name: "Select all" }));
    expect(within(d).getByText("3 of 3 selected")).toBeTruthy();
    fireEvent.click(within(d).getByRole("button", { name: "Clear selection" }));
    fireEvent.change(within(d).getByLabelText("Search channels"), { target: { value: "gen" } });
    fireEvent.click(within(d).getByRole("button", { name: "Select matching" }));
    fireEvent.change(within(d).getByLabelText("Search channels"), { target: { value: "" } });
    expect(within(d).getByText("1 of 3 selected")).toBeTruthy();
    expect(box(d, "general").checked).toBe(true);
  });

  it("shows an empty state when Slack lists no channels", async () => {
    setup({ channels: [] });
    fireEvent.click(await screen.findByRole("button", { name: "Manage channels" }));
    const d = await dialog();
    await within(d).findByText("No channels found");
    expect(within(d).queryByRole("list", { name: "Slack channels" })).toBeNull();
  });

  it("shows an error with a retry that recovers", async () => {
    const { backend } = setup();
    backend.state.override = (c) => (c.path.endsWith("/slack/channels") ? apiError(502, "SLACK_UNAVAILABLE", "x") : null);
    fireEvent.click(await screen.findByRole("button", { name: "Manage channels" }));
    const d = await dialog();
    await within(d).findByText("Couldn’t load channels");
    backend.state.override = null;
    fireEvent.click(within(d).getByRole("button", { name: "Try again" }));
    await within(d).findByRole("list", { name: "Slack channels" });
  });

  it.each([
    ["SLACK_SCOPE_MISSING", /additional Slack permissions/],
    ["SLACK_TOKEN_INVALID", /revoked or has expired/],
  ])("%s asks to reauthorize and sends the user through Slack's consent page", async (code, text) => {
    const { backend } = setup();
    backend.state.override = (c) => (c.path.endsWith("/slack/channels") ? apiError(409, code, "x") : null);
    fireEvent.click(await screen.findByRole("button", { name: "Manage channels" }));
    const d = await dialog();
    await within(d).findByText(text);
    fireEvent.click(within(d).getByRole("button", { name: "Reauthorize Slack" }));
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(1));
    expect(assign.mock.calls[0][0]).toMatch(/^https:\/\/slack\.com\/oauth\/v2\/authorize\?/);
  });

  it("explains rate limiting and offers a retry", async () => {
    const { backend } = setup();
    backend.state.override = (c) => (c.path.endsWith("/slack/channels") ? apiError(429, "SLACK_RATE_LIMITED", "x") : null);
    fireEvent.click(await screen.findByRole("button", { name: "Manage channels" }));
    const d = await dialog();
    await within(d).findByText(/Slack is busy/);
    expect(within(d).getByRole("button", { name: "Try again" })).toBeTruthy();
  });
});

describe("private channels and reauthorization", () => {
  it("prompts to reauthorize (in the dialog and on the card) when groups:read is missing", async () => {
    setup({
      channels: [channel("C001", "general")],
      connectionExtra: { missing_scopes: ["groups:read"], private_channels_available: false, scopes: ["channels:read"] },
    });
    await screen.findByText(/can’t discover private channels yet/);
    const d = await openDialog();
    expect(within(d).getByText(/Private channels aren’t available yet/)).toBeTruthy();
    fireEvent.click(within(d).getByRole("button", { name: "Reauthorize Slack" }));
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(1));
  });

  it("shows no reauthorization prompt when nothing is missing", async () => {
    setup();
    const d = await openDialog();
    expect(within(d).queryByText(/Private channels aren’t available yet/)).toBeNull();
    expect(screen.queryByText(/can’t discover private channels yet/)).toBeNull();
  });
});

describe("saving", () => {
  it("sends only the workspace and channel ids, confirms, closes and updates the count", async () => {
    const { backend } = setup({ saved: ["C002"] });
    const d = await openDialog();
    fireEvent.click(box(d, "general"));
    fireEvent.click(box(d, "random")); // deselect the saved one
    fireEvent.click(box(d, "secret-plans"));
    fireEvent.click(within(d).getByRole("button", { name: "Save selection" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const [call] = putCalls(backend);
    expect(call.body).toEqual({ workspace_id: WS, channel_ids: ["C001", "G003"] });
    expect(vi.mocked(toast.success).mock.calls.at(-1)![0]).toBe("Saved 2 Slack channels");
    await screen.findByText("2 channels selected");
    expect(backend.state.slackSelected[WS]).toEqual(["C001", "G003"]);
  });

  it("can clear the selection entirely", async () => {
    const { backend } = setup({ saved: ["C001"] });
    const d = await openDialog();
    fireEvent.click(within(d).getByRole("button", { name: "Clear selection" }));
    fireEvent.click(within(d).getByRole("button", { name: "Save selection" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(putCalls(backend)[0].body).toEqual({ workspace_id: WS, channel_ids: [] });
    await screen.findByText("No channels selected yet");
  });

  it("keeps the dialog open with an error when saving fails, without losing the choices", async () => {
    const { backend } = setup();
    const d = await openDialog();
    fireEvent.click(box(d, "general"));
    backend.state.override = (c) => (c.method === "PUT" ? apiError(422, "SLACK_CHANNEL_NOT_ACCESSIBLE", "x") : null);
    fireEvent.click(within(d).getByRole("button", { name: "Save selection" }));
    await within(d).findByRole("alert");
    expect(box(d, "general").checked).toBe(true);
    expect(screen.getByRole("dialog")).toBeTruthy();
  });

  it("sends one request however often Save is clicked", async () => {
    const { backend } = setup();
    const d = await openDialog();
    fireEvent.click(box(d, "general"));
    const save = within(d).getByRole("button", { name: "Save selection" });
    fireEvent.click(save);
    fireEvent.click(save);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(putCalls(backend)).toHaveLength(1);
  });

  it("notes channels that are no longer available, and lets the user save to drop them", async () => {
    const { backend } = setup({ saved: ["C001", "C777"] }); // C777 no longer listed
    const d = await openDialog();
    expect(within(d).getByText(/1 saved channel is no longer available/)).toBeTruthy();
    fireEvent.click(within(d).getByRole("button", { name: "Save selection" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(putCalls(backend)[0].body).toEqual({ workspace_id: WS, channel_ids: ["C001"] });
  });

  it("reopening after a save shows the saved state, not a stale list", async () => {
    setup();
    let d = await openDialog();
    fireEvent.click(box(d, "general"));
    fireEvent.click(within(d).getByRole("button", { name: "Save selection" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    d = await openDialog();
    expect(box(d, "general").checked).toBe(true);
    expect(within(d).getByText("1 of 3 selected")).toBeTruthy();
  });

  it("keeps saved selections after a page refresh (a fresh render reads them from the backend)", async () => {
    const { backend, unmount } = setup();
    let d = await openDialog();
    fireEvent.click(box(d, "random"));
    fireEvent.click(within(d).getByRole("button", { name: "Save selection" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    unmount();
    renderApp(<SlackIntegrationCard />);
    await screen.findByText("1 channel selected");
    d = await openDialog();
    expect(box(d, "random").checked).toBe(true);
    expect(backend.callsTo("GET", "/api/v1/connectors/slack/channels").length).toBeGreaterThanOrEqual(2);
  });
});

describe("closing without saving", () => {
  it("Cancel with no changes closes immediately and saves nothing", async () => {
    const { backend } = setup();
    const d = await openDialog();
    fireEvent.click(within(d).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(putCalls(backend)).toHaveLength(0);
  });

  it("asks before discarding unsaved changes, and Keep editing preserves them", async () => {
    const { backend } = setup();
    const d = await openDialog();
    fireEvent.click(box(d, "general"));
    fireEvent.click(within(d).getByRole("button", { name: "Cancel" }));
    const warning = await within(d).findByRole("alertdialog");
    expect(warning.textContent).toMatch(/unsaved changes/);
    fireEvent.click(within(warning).getByRole("button", { name: "Keep editing" }));
    expect(within(d).queryByRole("alertdialog")).toBeNull();
    expect(box(d, "general").checked).toBe(true);
    expect(putCalls(backend)).toHaveLength(0);
  });

  it("Discard changes closes without saving, and the next open starts from the saved state", async () => {
    const { backend } = setup();
    let d = await openDialog();
    fireEvent.click(box(d, "general"));
    fireEvent.click(within(d).getByRole("button", { name: "Cancel" }));
    fireEvent.click(await within(d).findByRole("button", { name: "Discard changes" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(putCalls(backend)).toHaveLength(0);
    d = await openDialog();
    expect(box(d, "general").checked).toBe(false);
  });

  it("the close (X) button and Escape are guarded the same way", async () => {
    setup();
    const d = await openDialog();
    fireEvent.click(box(d, "general"));
    fireEvent.click(within(d).getByRole("button", { name: "Close" }));
    await within(d).findByRole("alertdialog");
    fireEvent.click(within(d).getByRole("button", { name: "Keep editing" }));
    fireEvent.keyDown(d, { key: "Escape" });
    await within(d).findByRole("alertdialog");
    expect(screen.getByRole("dialog")).toBeTruthy();
  });
});

describe("isolation and secrets", () => {
  it("keys the channel cache by user and workspace, keeps no token anywhere, and drops the list when closed", async () => {
    const { client } = setup();
    const d = await openDialog();
    const keys = client.getQueryCache().getAll().map((q) => q.queryKey);
    expect(keys).toContainEqual(["slack", USER.id, WS, "channels"]);
    const dump = JSON.stringify(client.getQueryCache().getAll().map((q) => [q.queryKey, q.state.data])) + document.body.innerHTML;
    expect(dump).not.toMatch(/xoxb-|client_secret|access_token|refresh_token|encrypted_|Bearer/i);
    fireEvent.click(within(d).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(client.getQueryCache().find({ queryKey: ["slack", USER.id, WS, "channels"] })).toBeUndefined());
  });

  it("removes Manage channels once Slack is disconnected", async () => {
    setup();
    await screen.findByText("Acme Corp");
    fireEvent.click(screen.getByRole("button", { name: "Disconnect" }));
    fireEvent.click(within(await dialog()).getByRole("button", { name: "Disconnect" }));
    await screen.findByText("Slack isn’t connected");
    expect(screen.queryByRole("button", { name: "Manage channels" })).toBeNull();
  });
});
