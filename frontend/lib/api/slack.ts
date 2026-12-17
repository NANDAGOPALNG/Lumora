import type {
  SlackAuthorizeResponse,
  SlackDisconnectResponse,
  SlackStatusResponse,
} from "@/types/api";
import { apiFetch } from "@/lib/api/client";

const BASE = "/api/v1/connectors/slack";

/** Asks the backend for a Slack consent URL for this workspace. No secret is involved on the client. */
export function startSlackAuthorization(workspaceId: string): Promise<SlackAuthorizeResponse> {
  return apiFetch<SlackAuthorizeResponse>(`${BASE}/authorize`, {
    method: "POST",
    body: { workspace_id: workspaceId },
  });
}

export function getSlackStatus(workspaceId: string, signal?: AbortSignal): Promise<SlackStatusResponse> {
  return apiFetch<SlackStatusResponse>(`${BASE}/status?workspace_id=${encodeURIComponent(workspaceId)}`, {
    signal,
  });
}

/** Revokes the token at Slack (best effort) and deletes the stored credentials. */
export function disconnectSlack(connectorId: string): Promise<SlackDisconnectResponse> {
  return apiFetch<SlackDisconnectResponse>(`${BASE}/${encodeURIComponent(connectorId)}`, { method: "DELETE" });
}
