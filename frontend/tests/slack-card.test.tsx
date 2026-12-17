import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { toast } from "sonner";
import { SlackIntegrationCard } from "@/components/integrations/slack-integration-card";
import { apiError, USER } from "./helpers";
import { createFakeBackend, uuid, workspace } from "./fake-backend";
import { deferred, dialog } from "./ui-helpers";
import { renderApp } from "./render-app";

vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() }, Toaster: () => null }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }));

const assign = vi.fn();
beforeEach(() => {
  assign.mockReset();
  vi.stubGlobal("location", { ...window.location, assign, pathname: "/integrations", href: "http://localhost/integrations" });
});
afterEach(() => vi.unstubAllGlobals());

const connection = (n = 50) => ({
  connector_id: uuid(n), team_id: "T1", team_name: "Acme Corp", scopes: ["channels:read"], connected_at: "2026-12-01T10:00:00+00:00",
});
const one = () => [workspace(1, "Alpha")];
function setup(options: Parameters<typeof createFakeBackend>[0] = { workspaces: one() }, initialResult: React.ComponentProps<typeof SlackIntegrationCard>["initialResult"] = null) {
  const backend = createFakeBackend(options);
  return { backend, ...renderApp(<SlackIntegrationCard initialResult={initialResult} />) };
}

describe("Slack card", () => {
  it("shows a loading state, then not-connected with a Connect action", async () => {
    setup();
    expect(screen.getByLabelText("Loading Slack")).toBeTruthy();
    await screen.findByText("Slack isn’t connected");
    expect((screen.getByRole("button", { name: "Connect Slack" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("redirects to Slack's consent page only", async () => {
    const { backend } = setup();
    await screen.findByText("Slack isn’t connected");
    fireEvent.click(screen.getByRole("button", { name: "Connect Slack" }));
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(1));
    expect(assign.mock.calls[0][0]).toMatch(/^https:\/\/slack\.com\/oauth\/v2\/authorize\?/);
    expect(backend.callsTo("POST", "/api/v1/connectors/slack/authorize")[0].body).toEqual({ workspace_id: uuid(1) });
  });

  it("refuses to navigate to an unexpected URL", async () => {
    const { backend } = setup();
    backend.state.override = (c) =>
      c.path.endsWith("/slack/authorize")
        ? new Response(JSON.stringify({ authorization_url: "https://evil.example/oauth", expires_in: 600 }), { status: 200, headers: { "content-type": "application/json" } })
        : null;
    await screen.findByText("Slack isn’t connected");
    fireEvent.click(screen.getByRole("button", { name: "Connect Slack" }));
    await screen.findByRole("alert");
    expect(assign).not.toHaveBeenCalled();
  });

  it("explains a server where Slack isn't configured", async () => {
    const { backend } = setup();
    backend.state.override = (c) =>
      c.path.endsWith("/slack/authorize") ? apiError(503, "SLACK_NOT_CONFIGURED", "x") : null;
    await screen.findByText("Slack isn’t connected");
    fireEvent.click(screen.getByRole("button", { name: "Connect Slack" }));
    expect((await screen.findByRole("alert")).textContent).toMatch(/isn’t set up on this server/);
    expect(assign).not.toHaveBeenCalled();
  });

  it("shows the connected workspace and no connect button", async () => {
    const backend = createFakeBackend({ workspaces: one() });
    backend.state.slack[uuid(1)] = connection();
    renderApp(<SlackIntegrationCard />);
    await screen.findByText("Acme Corp");
    expect(screen.queryByRole("button", { name: "Connect Slack" })).toBeNull();
    expect(screen.getByRole("button", { name: "Disconnect" })).toBeTruthy();
  });

  it("asks for confirmation, disconnects once and confirms revocation", async () => {
    const backend = createFakeBackend({ workspaces: one() });
    backend.state.slack[uuid(1)] = connection();
    const gate = deferred();
    backend.state.slackDisconnectGate = () => gate.promise;
    renderApp(<SlackIntegrationCard />);
    await screen.findByText("Acme Corp");
    fireEvent.click(screen.getByRole("button", { name: "Disconnect" }));
    const d = await dialog();
    expect(backend.callsTo("DELETE", `/api/v1/connectors/slack/${uuid(50)}`)).toHaveLength(0);
    const confirm = within(d).getByRole("button", { name: "Disconnect" });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    gate.resolve();
    await screen.findByText("Slack isn’t connected");
    expect(backend.callsTo("DELETE", `/api/v1/connectors/slack/${uuid(50)}`)).toHaveLength(1);
    expect(vi.mocked(toast.success).mock.calls.at(-1)![0]).toMatch(/revoked/);
  });

  it("cancelling the dialog changes nothing", async () => {
    const backend = createFakeBackend({ workspaces: one() });
    backend.state.slack[uuid(1)] = connection();
    renderApp(<SlackIntegrationCard />);
    await screen.findByText("Acme Corp");
    fireEvent.click(screen.getByRole("button", { name: "Disconnect" }));
    fireEvent.click(within(await dialog()).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(backend.callsTo("DELETE", `/api/v1/connectors/slack/${uuid(50)}`)).toHaveLength(0);
    expect(screen.getByText("Acme Corp")).toBeTruthy();
  });

  it("tells the user when Slack could not confirm revocation", async () => {
    const backend = createFakeBackend({ workspaces: one() });
    backend.state.slack[uuid(1)] = connection();
    backend.state.slackTokenRevoked = false;
    renderApp(<SlackIntegrationCard />);
    await screen.findByText("Acme Corp");
    fireEvent.click(screen.getByRole("button", { name: "Disconnect" }));
    fireEvent.click(within(await dialog()).getByRole("button", { name: "Disconnect" }));
    await screen.findByText("Slack isn’t connected");
    expect(vi.mocked(toast.success).mock.calls.at(-1)![0]).toMatch(/couldn’t confirm/);
  });

  it("keeps the dialog open with an error when disconnect fails", async () => {
    const backend = createFakeBackend({ workspaces: one() });
    backend.state.slack[uuid(1)] = connection();
    renderApp(<SlackIntegrationCard />);
    await screen.findByText("Acme Corp");
    backend.state.override = (c) => (c.method === "DELETE" ? apiError(500, "INTERNAL_ERROR", "boom") : null);
    fireEvent.click(screen.getByRole("button", { name: "Disconnect" }));
    fireEvent.click(within(await dialog()).getByRole("button", { name: "Disconnect" }));
    expect(await within(await dialog()).findByRole("alert")).toBeTruthy();
    expect(screen.getAllByText("Acme Corp").length).toBeGreaterThan(0);
  });

  it("shows an error with retry when status fails, then recovers", async () => {
    const { backend } = setup();
    backend.state.override = (c) => (c.path.endsWith("/slack/status") ? apiError(500, "INTERNAL_ERROR", "boom") : null);
    await screen.findByText("Couldn’t load the Slack connection");
    backend.state.override = null;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText("Slack isn’t connected");
  });

  it.each([
    [{ kind: "connected", workspaceId: null }, /Slack is connected/, "status"],
    [{ kind: "denied", workspaceId: null }, /declined/, "alert"],
    [{ kind: "error", reason: "invalid_state", workspaceId: null }, /expired or was already used/, "alert"],
  ] as const)("shows the callback result %#", async (result, text, role) => {
    setup({ workspaces: one() }, result);
    const banner = await screen.findByText(text);
    expect(banner.closest(`[role=${role}]`)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(text)).toBeNull();
  });

  it("clears the callback parameters from the address bar and refreshes status", async () => {
    const spy = vi.spyOn(window.history, "replaceState");
    const { backend } = setup({ workspaces: one() }, { kind: "connected", workspaceId: uuid(1) });
    await screen.findByText("Slack isn’t connected");
    expect(spy).toHaveBeenCalledWith(null, "", "/integrations");
    expect(backend.callsTo("GET", "/api/v1/connectors/slack/status").length).toBeGreaterThan(0);
  });

  it("asks for a workspace first when there is none", async () => {
    setup({ workspaces: [] });
    await screen.findByText("Slack needs a workspace");
    expect(screen.getByRole("button", { name: "Connect Slack" }).hasAttribute("disabled")).toBe(true);
  });

  it("shows each workspace's own connection and never queries a foreign one", async () => {
    const backend = createFakeBackend({ workspaces: [workspace(1, "Alpha"), workspace(2, "Beta"), workspace(3, "Foreign", "someone-else")] });
    backend.state.slack[uuid(2)] = connection();
    renderApp(<SlackIntegrationCard />);
    await screen.findByText("Choose a workspace to see its Slack connection.");
    const select = screen.getByLabelText("Workspace") as HTMLSelectElement;
    expect([...select.options].map((o) => o.textContent)).not.toContain("Foreign");
    fireEvent.change(select, { target: { value: uuid(1) } });
    await screen.findByText("Slack isn’t connected");
    fireEvent.change(select, { target: { value: uuid(2) } });
    await screen.findByText("Acme Corp");
    const queried = backend.callsTo("GET", "/api/v1/connectors/slack/status").map((c) => c.query.get("workspace_id"));
    expect(queried).not.toContain(uuid(3));
  });

  it("keeps secrets out of the page and the query cache", async () => {
    const backend = createFakeBackend({ workspaces: one() });
    backend.state.slack[uuid(1)] = connection();
    const { client, container } = renderApp(<SlackIntegrationCard />);
    await screen.findByText("Acme Corp");
    const dump = JSON.stringify(client.getQueryCache().getAll().map((q) => [q.queryKey, q.state.data])) + container.innerHTML;
    expect(dump).not.toMatch(/xoxb-|client_secret|access_token|refresh_token|encrypted_/i);
    expect(client.getQueryCache().getAll().some((q) => q.queryKey[0] === "slack" && q.queryKey[1] === USER.id && q.queryKey[2] === uuid(1))).toBe(true);
  });
});
