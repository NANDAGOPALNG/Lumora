"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { CheckCircle2, FolderKanban, Hash, TriangleAlert, X } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { useAuth } from "@/hooks/use-auth";
import { useSlackStatus, useStartSlackConnect } from "@/hooks/use-slack";
import { useWorkspaces } from "@/hooks/use-workspaces";
import { ApiError } from "@/lib/api/client";
import { describeApiError } from "@/lib/api/errors";
import { formatDateTime } from "@/lib/format";
import { describeSlackFailure, isSlackAuthorizationUrl, type SlackCallbackResult } from "@/lib/slack";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { EmptyState } from "@/components/shared/empty-state";
import { DisconnectSlackDialog } from "@/components/integrations/disconnect-slack-dialog";
import { SlackChannelsDialog } from "@/components/integrations/slack-channels-dialog";
import { SlackSyncPanel } from "@/components/integrations/slack-sync-panel";

function describeConnectError(error: unknown): string {
  if (error instanceof ApiError && error.code === "SLACK_NOT_CONFIGURED") {
    return "Slack isn’t set up on this server yet. Ask an administrator to configure it.";
  }
  return describeApiError(error);
}

/**
 * Connects a workspace to a Slack workspace through Slack's OAuth consent screen. The bot token never
 * reaches the browser: the backend exchanges the code, encrypts the token and only reports whether
 * (and to which Slack workspace) the connection exists. The user then picks channels and starts an
 * import, which the server runs in the background; the card follows its progress.
 */
export function SlackIntegrationCard({ initialResult = null }: { initialResult?: SlackCallbackResult | null }) {
  const client = useQueryClient();
  const { user } = useAuth();
  const workspacesQuery = useWorkspaces();
  const workspaces = workspacesQuery.data ?? [];
  const [workspaceChoice, setWorkspaceChoice] = useState<string | null>(initialResult?.workspaceId ?? null);
  const [result, setResult] = useState<SlackCallbackResult | null>(initialResult);
  const [disconnectOpen, setDisconnectOpen] = useState(false);
  const [channelsOpen, setChannelsOpen] = useState(false);

  const workspaceId =
    (workspaceChoice && workspaces.some((w) => w.id === workspaceChoice) ? workspaceChoice : null) ??
    (workspaces.length === 1 ? workspaces[0].id : null);
  const workspaceName = workspaces.find((w) => w.id === workspaceId)?.name;

  const statusQuery = useSlackStatus(workspaceId);
  const connect = useStartSlackConnect();

  // The backend callback redirects here with ?slack=connected|denied|error, which the page parses
  // and passes in as `initialResult`. Clear it from the address bar so a refresh doesn't repeat it,
  // and refresh the connection status.
  useEffect(() => {
    if (!initialResult) return;
    window.history.replaceState(null, "", window.location.pathname);
    void client.invalidateQueries({ queryKey: ["slack", user?.id ?? "anonymous"] });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function startConnect() {
    if (!workspaceId) return;
    setResult(null);
    try {
      const { authorization_url } = await connect.mutateAsync(workspaceId);
      if (!isSlackAuthorizationUrl(authorization_url)) {
        throw new Error("unexpected authorization URL");
      }
      window.location.assign(authorization_url);
    } catch (error) {
      if (!(error instanceof ApiError)) {
        setResult({ kind: "error", reason: "unknown", workspaceId });
      }
    }
  }

  const status = statusQuery.data;
  let body: React.ReactNode;
  if (workspacesQuery.isError && !workspacesQuery.data) {
    body = (
      <EmptyState
        icon={TriangleAlert}
        title="Couldn’t load workspaces for Slack"
        description={describeApiError(workspacesQuery.error)}
        className="py-8"
        action={
          <Button onClick={() => void workspacesQuery.refetch()} loading={workspacesQuery.isFetching}>
            Retry
          </Button>
        }
      />
    );
  } else if (!workspacesQuery.data) {
    body = <Skeleton className="h-20 w-full rounded-xl" role="status" aria-label="Loading Slack" />;
  } else if (workspaces.length === 0) {
    body = (
      <EmptyState
        icon={FolderKanban}
        title="Slack needs a workspace"
        description="A Slack connection belongs to one of your workspaces."
        className="py-8"
        action={
          <Button asChild>
            <Link href="/workspaces">Open workspaces</Link>
          </Button>
        }
      />
    );
  } else if (workspaceId === null) {
    body = (
      <p className="rounded-lg border border-dashed px-4 py-6 text-center text-sm text-muted-foreground">
        Choose a workspace to see its Slack connection.
      </p>
    );
  } else if (statusQuery.isError && !status) {
    body = (
      <EmptyState
        icon={TriangleAlert}
        title="Couldn’t load the Slack connection"
        description={describeApiError(statusQuery.error)}
        className="py-8"
        action={
          <Button onClick={() => void statusQuery.refetch()} loading={statusQuery.isFetching}>
            Retry
          </Button>
        }
      />
    );
  } else if (!status) {
    body = <Skeleton className="h-16 w-full rounded-xl" role="status" aria-label="Loading Slack connection status" />;
  } else if (status.connected && status.connector_id) {
    const selected = status.selected_channel_count;
    const needsReauth = status.missing_scopes.length > 0;
    body = (
      <div className="space-y-3">
        <div className="flex flex-col gap-3 rounded-xl border px-4 py-3.5 sm:flex-row sm:items-center sm:justify-between">
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <p className="truncate text-sm font-medium">{status.team_name}</p>
              <Badge variant="outline">Connected</Badge>
            </div>
            <p className="text-xs text-muted-foreground">
              Connected to {workspaceName}
              {status.connected_at ? ` · ${formatDateTime(status.connected_at)}` : ""}
            </p>
            <p className="text-xs text-muted-foreground">
              {selected === 0
                ? "No channels selected yet"
                : `${selected} ${selected === 1 ? "channel" : "channels"} selected`}
            </p>
          </div>
          <div className="flex shrink-0 flex-wrap gap-2">
            <Button onClick={() => setChannelsOpen(true)}>Manage channels</Button>
            <Button variant="outline" onClick={() => setDisconnectOpen(true)}>
              Disconnect
            </Button>
          </div>
        </div>
        <SlackSyncPanel
          workspaceId={workspaceId!}
          selectedCount={selected}
          missingHistoryScopes={status.missing_history_scopes ?? []}
          onReauthorize={() => void startConnect()}
          reauthorizing={connect.isPending}
        />
        {needsReauth && (
          <div className="flex flex-col gap-2 rounded-lg border px-3.5 py-3 text-sm sm:flex-row sm:items-center sm:justify-between">
            <p>
              {status.missing_scopes.includes("channels:read")
                ? "Lumora needs more Slack permissions to list channels."
                : "Lumora can’t discover private channels yet. Reauthorize Slack to enable it."}
            </p>
            <Button variant="outline" size="sm" onClick={() => void startConnect()} loading={connect.isPending}>
              Reauthorize Slack
            </Button>
          </div>
        )}
      </div>
    );
  } else {
    body = (
      <EmptyState
        icon={Hash}
        title="Slack isn’t connected"
        description={`Connect a Slack workspace to ${workspaceName}. You’ll approve Lumora in Slack and come straight back.`}
        className="py-8"
      />
    );
  }

  const connected = Boolean(status?.connected);
  return (
    <section aria-labelledby="slack-heading" className="space-y-5 rounded-xl border bg-card p-5">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex gap-4">
          <span className="flex size-10 shrink-0 items-center justify-center rounded-lg bg-secondary text-muted-foreground">
            <Hash className="size-5" aria-hidden />
          </span>
          <div className="space-y-1.5">
            <div className="flex flex-wrap items-center gap-2">
              <h2 id="slack-heading" className="text-[15px] font-semibold">
                Slack
              </h2>
              <Badge variant="outline">No messages imported</Badge>
            </div>
            <p className="max-w-prose text-sm leading-relaxed text-muted-foreground">
              Authorise Lumora in your Slack workspace, choose which channels it should use, then import their
              recent threads so you can search them. Nothing is imported until you start it. Lumora stores the
              access token encrypted and never shows it.
            </p>
          </div>
        </div>
        {!connected && (
          <div className="shrink-0">
            <Button
              onClick={() => void startConnect()}
              disabled={workspaceId === null || statusQuery.isPending}
              loading={connect.isPending}
            >
              Connect Slack
            </Button>
          </div>
        )}
      </div>

      {result && (
        <div
          role={result.kind === "connected" ? "status" : "alert"}
          className="flex items-start gap-2.5 rounded-lg border px-3.5 py-3 text-sm"
        >
          {result.kind === "connected" ? (
            <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden />
          ) : (
            <TriangleAlert className="mt-0.5 size-4 shrink-0 text-destructive" aria-hidden />
          )}
          <p className="flex-1">
            {result.kind === "connected" && "Slack is connected."}
            {result.kind === "denied" && "You declined the Slack authorisation, so nothing was connected."}
            {result.kind === "error" && describeSlackFailure(result.reason)}
          </p>
          <Button variant="ghost" size="icon-sm" aria-label="Dismiss" onClick={() => setResult(null)}>
            <X />
          </Button>
        </div>
      )}
      {connect.isError && (
        <p role="alert" className="text-sm text-destructive">
          {describeConnectError(connect.error)}
        </p>
      )}

      {workspaces.length > 0 && (
        <div className="grid max-w-xs gap-1.5">
          <label htmlFor="slack-workspace" className="text-xs font-medium text-muted-foreground">
            Workspace
          </label>
          <Select
            id="slack-workspace"
            value={workspaceId ?? ""}
            onChange={(event) => setWorkspaceChoice(event.target.value || null)}
          >
            {workspaceId === null && <option value="">Choose a workspace…</option>}
            {workspaces.map((workspace) => (
              <option key={workspace.id} value={workspace.id} aria-label={`Slack: ${workspace.name}`}>
                {workspace.name}
              </option>
            ))}
          </Select>
        </div>
      )}

      {body}

      {/* Mounted only while open, so the live channel list (and its draft) never outlives a visit. */}
      {status?.connected && workspaceId && channelsOpen && (
        <SlackChannelsDialog
          open={channelsOpen}
          onOpenChange={setChannelsOpen}
          workspaceId={workspaceId}
          teamName={status.team_name ?? "Slack"}
          onReauthorize={() => void startConnect()}
          reauthorizing={connect.isPending}
        />
      )}

      {status?.connected && status.connector_id && workspaceId && (
        <DisconnectSlackDialog
          connectorId={status.connector_id}
          workspaceId={workspaceId}
          teamName={status.team_name ?? "Slack"}
          open={disconnectOpen}
          onOpenChange={setDisconnectOpen}
        />
      )}
    </section>
  );
}
