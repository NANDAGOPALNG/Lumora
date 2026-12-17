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
      });
      void client.invalidateQueries({ queryKey: slackStatusKey(userId, workspaceId) });
      void client.invalidateQueries({ queryKey: ["connectors", userId ?? "anonymous", workspaceId] });
    },
    onError: (_error, { workspaceId }) => {
      void client.invalidateQueries({ queryKey: slackStatusKey(userId, workspaceId) });
    },
  });
}
