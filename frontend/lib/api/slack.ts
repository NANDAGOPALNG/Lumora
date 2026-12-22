import type {
  SlackAuthorizeResponse,
  SlackChannelsResponse,
  SlackSelectionResponse,
  SlackDisconnectResponse,
  SlackStatusResponse,
  SlackSyncRun,
  SlackSyncStatusResponse,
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

/** Channels the bot can discover, each flagged with its saved selection state. Fetched live from Slack. */
export function getSlackChannels(workspaceId: string, signal?: AbortSignal): Promise<SlackChannelsResponse> {
  return apiFetch<SlackChannelsResponse>(`${BASE}/channels?workspace_id=${encodeURIComponent(workspaceId)}`, {
    signal,
  });
}

/** Saves the complete desired selection (channel ids only; the server fetches the metadata itself). */
export function saveSlackChannelSelection(
  workspaceId: string,
  channelIds: string[],
): Promise<SlackSelectionResponse> {
  return apiFetch<SlackSelectionResponse>(`${BASE}/channels/selection`, {
    method: "PUT",
    body: { workspace_id: workspaceId, channel_ids: channelIds },
  });
}

/**
 * Queues an import of the saved channel selection. Only the Lumora workspace id is sent: the server
 * resolves the Slack connection itself and never accepts a token, connector or channel list here.
 */
export function startSlackSync(workspaceId: string): Promise<SlackSyncRun> {
  return apiFetch<SlackSyncRun>(`${BASE}/sync`, { method: "POST", body: { workspace_id: workspaceId } });
}

export function getSlackSyncStatus(workspaceId: string, signal?: AbortSignal): Promise<SlackSyncStatusResponse> {
  return apiFetch<SlackSyncStatusResponse>(`${BASE}/sync/status?workspace_id=${encodeURIComponent(workspaceId)}`, {
    signal,
  });
}
