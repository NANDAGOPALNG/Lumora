"use client";

import { RefreshCw, TriangleAlert } from "lucide-react";
import { useSlackSyncStatus, useStartSlackSync } from "@/hooks/use-slack";
import { ApiError } from "@/lib/api/client";
import { describeApiError } from "@/lib/api/errors";
import { formatDateTime } from "@/lib/format";
import type { SlackSyncRun } from "@/types/api";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

function describeStartError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === "SLACK_SYNC_ALREADY_RUNNING") return "An import is already running.";
    if (error.code === "NO_CHANNELS_SELECTED") return "Select at least one channel to import.";
    if (error.code === "SLACK_TOKEN_INVALID") return "Slack access is unusable. Reconnect Slack to continue.";
  }
  return describeApiError(error);
}

function summarize(run: SlackSyncRun): string {
  const parts = [`${plural(run.threads_added, "new thread", "new threads")}`];
  if (run.threads_updated > 0) parts.push(`${run.threads_updated} updated`);
  if (run.threads_unchanged > 0) parts.push(`${run.threads_unchanged} unchanged`);
  if (run.documents_deleted > 0) parts.push(`${run.documents_deleted} removed`);
  return parts.join(" · ");
}

interface Props {
  workspaceId: string;
  selectedCount: number;
  /** History scopes the installation lacks; importing needs a reauthorization first. */
  missingHistoryScopes: string[];
  onReauthorize: () => void;
  reauthorizing: boolean;
}

/**
 * Starts and follows an import of the selected Slack channels. The browser only ever says "import this
 * workspace's selection"; what is read, from where, and with which token is decided by the server.
 * Failure wording comes from fixed server messages, never from raw Slack errors.
 */
export function SlackSyncPanel({ workspaceId, selectedCount, missingHistoryScopes, onReauthorize, reauthorizing }: Props) {
  const query = useSlackSyncStatus(workspaceId, true);
  const start = useStartSlackSync();
  const data = query.data;
  const run = data?.run ?? null;
  const active = run?.active === true;
  const needsHistoryScopes = missingHistoryScopes.length > 0;
  const failedChannels = run?.channel_results.filter((c) => c.status === "failed") ?? [];
  const partialChannels = run?.channel_results.filter((c) => c.status === "partial") ?? [];
  const finishedWithProblems = run !== null && !active && (run.status === "failed" || run.status === "completed_with_errors");
  const reauthorize = needsHistoryScopes || (run?.reauthorize === true && !active);

  function begin() {
    start.mutate(workspaceId);
  }

  return (
    <div className="space-y-3 rounded-xl border px-4 py-3.5" aria-label="Slack message import">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="min-w-0 space-y-1">
          <p className="text-sm font-medium">Import messages</p>
          <p className="text-xs text-muted-foreground">
            Imports the last 90 days of threads from your selected channels so you can search them. Re-importing
            updates existing threads instead of duplicating them.
          </p>
          {data && (
            <p className="text-xs text-muted-foreground">
              {data.documents_imported === 0
                ? "No Slack threads imported yet"
                : `${plural(data.documents_imported, "Slack thread", "Slack threads")} imported`}
            </p>
          )}
        </div>
        <div className="shrink-0">
          <Button
            variant="outline"
            onClick={begin}
            loading={start.isPending}
            disabled={selectedCount === 0 || active || needsHistoryScopes}
          >
            <RefreshCw aria-hidden />
            {active ? "Importing…" : "Import selected channels"}
          </Button>
        </div>
      </div>

      {selectedCount === 0 && !active && (
        <p className="text-xs text-muted-foreground">Select at least one channel to import.</p>
      )}

      {query.isPending && <Skeleton className="h-6 w-full rounded-md" role="status" aria-label="Loading import status" />}

      {query.isError && !data && (
        <p role="alert" className="text-sm text-destructive">
          Couldn’t load the import status. {describeApiError(query.error)}{" "}
          <button type="button" className="underline" onClick={() => void query.refetch()}>
            Retry
          </button>
        </p>
      )}

      {start.isError && (
        <p role="alert" className="text-sm text-destructive">
          {describeStartError(start.error)}
        </p>
      )}

      {run && active && (
        <div role="status" aria-live="polite" className="space-y-1 text-sm">
          <p>
            {run.status === "queued" ? "Waiting to start…" : "Importing…"}{" "}
            <span className="text-muted-foreground">
              {run.channels_completed + run.channels_failed} of {run.channels_total}{" "}
              {run.channels_total === 1 ? "channel" : "channels"} ·{" "}
              {plural(run.threads_added + run.threads_updated + run.threads_unchanged, "thread", "threads")} processed
            </span>
          </p>
        </div>
      )}

      {run && !active && run.status === "completed" && (
        <p role="status" className="text-sm">
          Import finished: {summarize(run)}
          {run.finished_at ? <span className="text-muted-foreground"> · {formatDateTime(run.finished_at)}</span> : null}
        </p>
      )}

      {run && !active && run.status === "completed_with_errors" && (
        <p role="status" className="text-sm">
          Import finished with problems: {summarize(run)}
        </p>
      )}

      {run && !active && run.status === "failed" && (
        <div role="alert" className="flex items-start gap-2 text-sm text-destructive">
          <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
          <p>{run.message ?? "The import failed."}</p>
        </div>
      )}

      {run && !active && failedChannels.length > 0 && (
        <ul aria-label="Channels that couldn’t be imported" className="space-y-1 text-sm">
          {failedChannels.map((c) => (
            <li key={c.channel_id}>
              <span className="font-medium">#{c.name}</span>
              <span className="text-muted-foreground"> — {c.message}</span>
            </li>
          ))}
        </ul>
      )}

      {run && !active && (partialChannels.length > 0 || run.threads_failed > 0) && (
        <p className="text-xs text-muted-foreground">
          {run.threads_failed > 0 && `${plural(run.threads_failed, "thread", "threads")} couldn’t be imported. `}
          {partialChannels.some((c) => c.truncated) && "Some channels have more messages than one import reads. "}
          Run the import again to pick up the rest.
        </p>
      )}

      {reauthorize && (
        <div className="flex flex-col gap-2 rounded-lg border px-3.5 py-3 text-sm sm:flex-row sm:items-center sm:justify-between">
          <p>
            {needsHistoryScopes
              ? "Lumora needs permission to read channel messages. Reauthorize Slack to import."
              : "Slack needs to be reauthorized before importing again."}
          </p>
          <Button variant="outline" size="sm" onClick={onReauthorize} loading={reauthorizing}>
            Reauthorize Slack
          </Button>
        </div>
      )}

      {finishedWithProblems && !reauthorize && selectedCount > 0 && (
        <Button variant="outline" size="sm" onClick={begin} loading={start.isPending}>
          Retry import
        </Button>
      )}
    </div>
  );
}
