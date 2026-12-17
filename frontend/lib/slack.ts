/** Only ever send the browser to Slack's own consent page over HTTPS. */
export function isSlackAuthorizationUrl(raw: string): boolean {
  try {
    const url = new URL(raw);
    return url.protocol === "https:" && url.hostname === "slack.com" && url.pathname === "/oauth/v2/authorize";
  } catch {
    return false;
  }
}

export type SlackCallbackResult =
  | { kind: "connected"; workspaceId: string | null }
  | { kind: "denied"; workspaceId: string | null }
  | { kind: "error"; reason: string; workspaceId: string | null };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Reads the `?slack=…&reason=…&workspace_id=…` outcome the backend callback redirects with. */
export function parseSlackCallback(search: string): SlackCallbackResult | null {
  const params = new URLSearchParams(search);
  const outcome = params.get("slack");
  const rawWorkspace = params.get("workspace_id");
  const workspaceId = rawWorkspace && UUID.test(rawWorkspace) ? rawWorkspace : null;
  if (outcome === "connected") return { kind: "connected", workspaceId };
  if (outcome === "denied") return { kind: "denied", workspaceId };
  if (outcome === "error") {
    const reason = params.get("reason") ?? "";
    return { kind: "error", reason: /^[a-z_]{1,40}$/.test(reason) ? reason : "unknown", workspaceId };
  }
  return null;
}

const REASON_MESSAGES: Record<string, string> = {
  invalid_state: "That sign-in link expired or was already used. Please start again.",
  missing_code: "Slack didn’t send an authorisation code. Please try again.",
  exchange_failed: "Slack didn’t accept the authorisation. Please try again.",
  verification_failed: "Couldn’t verify the Slack connection. Please try again.",
  unsupported_install: "Enterprise Grid organisation-wide installs aren’t supported yet.",
  different_workspace_connected:
    "This Lumora workspace is already connected to a different Slack workspace. Disconnect it first.",
  connection_conflict: "Another connection was being set up at the same time. Please try again.",
  not_configured: "Slack isn’t set up on this server yet.",
  workspace_not_found: "That workspace no longer exists.",
  slack_error: "Slack reported a problem. Please try again.",
  server_error: "Something went wrong on our side. Please try again.",
};

export function describeSlackFailure(reason: string): string {
  return REASON_MESSAGES[reason] ?? "Couldn’t connect Slack. Please try again.";
}
