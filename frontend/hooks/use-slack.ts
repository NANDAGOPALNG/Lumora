"use client";

import { useMutation, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query";
import { useAuth } from "@/hooks/use-auth";
import * as slackApi from "@/lib/api/slack";

/** Keys hold the user and workspace ids only, never a token. */
export const slackStatusKey = (userId: string | null, workspaceId: string): QueryKey => [
  "slack",
  userId ?? "anonymous",
  workspaceId,
];

function useSession() {
  const { user, status } = useAuth();
  return { userId: user?.id ?? null, signedIn: status === "authenticated" && user !== null };
}

export const slackChannelsKey = (userId: string | null, workspaceId: string): QueryKey => [
  "slack",
  userId ?? "anonymous",
  workspaceId,
  "channels",
];

export const slackSyncKey = (userId: string | null, workspaceId: string): QueryKey => [
  "slack",
  userId ?? "anonymous",
  workspaceId,
  "sync",
];

const SYNC_POLL_MS = 2000;

/** Latest import run. Polls only while a run is queued or running. */
export function useSlackSyncStatus(workspaceId: string | null, enabled: boolean) {
  const { userId, signedIn } = useSession();
  return useQuery({
    queryKey: slackSyncKey(userId, workspaceId ?? ""),
    queryFn: ({ signal }) => slackApi.getSlackSyncStatus(workspaceId!, signal),
    enabled: enabled && signedIn && workspaceId !== null,
    refetchInterval: (query) => (query.state.data?.run?.active ? SYNC_POLL_MS : false),
  });
}

export function useStartSlackSync() {
  const client = useQueryClient();
  const { userId } = useSession();
  return useMutation({
    mutationFn: (workspaceId: string) => slackApi.startSlackSync(workspaceId),
    onSettled: (_run, _error, workspaceId) => {
      void client.invalidateQueries({ queryKey: slackSyncKey(userId, workspaceId) });
    },
  });
}

export function useSlackStatus(workspaceId: string | null) {
  const { userId, signedIn } = useSession();
  return useQuery({
    queryKey: slackStatusKey(userId, workspaceId ?? ""),
    queryFn: ({ signal }) => slackApi.getSlackStatus(workspaceId!, signal),
    enabled: signedIn && workspaceId !== null,
  });
}

/** Resolves with Slack's consent URL; the caller sends the browser there. */
export function useStartSlackConnect() {
  return useMutation({ mutationFn: (workspaceId: string) => slackApi.startSlackAuthorization(workspaceId) });
}

export function useDisconnectSlack() {
  const client = useQueryClient();
  const { userId } = useSession();
  return useMutation({
    mutationFn: ({ connectorId }: { connectorId: string; workspaceId: string }) =>
      slackApi.disconnectSlack(connectorId),
    onSuccess: (_result, { workspaceId }) => {
      client.setQueryData(slackStatusKey(userId, workspaceId), {
        connected: false,
        connector_id: null,
        team_id: null,
        team_name: null,
        scopes: [],
        connected_at: null,
        missing_scopes: [],
        private_channels_available: false,
        selected_channel_count: 0,
        missing_history_scopes: [],
      });
      client.removeQueries({ queryKey: slackSyncKey(userId, workspaceId) });
      void client.invalidateQueries({ queryKey: slackStatusKey(userId, workspaceId) });
      void client.invalidateQueries({ queryKey: ["connectors", userId ?? "anonymous", workspaceId] });
    },
    onError: (_error, { workspaceId }) => {
      void client.invalidateQueries({ queryKey: slackStatusKey(userId, workspaceId) });
    },
  });
}

/** Live channel list; only fetched while the picker is open, and never kept stale. */
export function useSlackChannels(workspaceId: string | null, enabled: boolean) {
  const { userId, signedIn } = useSession();
  return useQuery({
    queryKey: slackChannelsKey(userId, workspaceId ?? ""),
    queryFn: ({ signal }) => slackApi.getSlackChannels(workspaceId!, signal),
    enabled: enabled && signedIn && workspaceId !== null,
    staleTime: 0,
    gcTime: 0,
    retry: false,
  });
}

export function useSaveSlackChannels() {
  const client = useQueryClient();
  const { userId } = useSession();
  return useMutation({
    mutationFn: ({ workspaceId, channelIds }: { workspaceId: string; channelIds: string[] }) =>
      slackApi.saveSlackChannelSelection(workspaceId, channelIds),
    onSuccess: (_result, { workspaceId }) => {
      // The status carries the saved count the card shows.
      void client.invalidateQueries({ queryKey: slackStatusKey(userId, workspaceId), exact: true });
      void client.invalidateQueries({ queryKey: slackSyncKey(userId, workspaceId) });
    },
  });
}
