"use client";

import { useMemo, useState } from "react";
import { Hash, Lock, Search, TriangleAlert } from "lucide-react";
import { toast } from "sonner";
import { useSaveSlackChannels, useSlackChannels } from "@/hooks/use-slack";
import { ApiError } from "@/lib/api/client";
import { describeApiError } from "@/lib/api/errors";
import type { SlackChannelsResponse } from "@/types/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { EmptyState } from "@/components/shared/empty-state";

interface Props {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  workspaceId: string;
  teamName: string;
  /** Sends the user through Slack's consent screen again (adds missing permissions). */
  onReauthorize: () => void;
  reauthorizing: boolean;
}

function describeChannelsError(error: unknown): { message: string; reauthorize: boolean; retry: boolean } {
  if (error instanceof ApiError) {
    if (error.code === "SLACK_SCOPE_MISSING") {
      return {
        message: "Lumora needs additional Slack permissions to list channels. Reauthorize Slack to continue.",
        reauthorize: true,
        retry: false,
      };
    }
    if (error.code === "SLACK_TOKEN_INVALID") {
      return {
        message: "Slack access was revoked or has expired. Reauthorize Slack to continue.",
        reauthorize: true,
        retry: false,
      };
    }
    if (error.code === "SLACK_RATE_LIMITED") {
      return { message: "Slack is busy right now. Try again in a moment.", reauthorize: false, retry: true };
    }
    if (error.code === "SLACK_UNAVAILABLE") {
      return { message: "Couldn’t reach Slack. Please try again.", reauthorize: false, retry: true };
    }
  }
  return { message: describeApiError(error), reauthorize: false, retry: true };
}

/**
 * Lets the user choose which Slack channels Lumora should use. Choosing channels does not import
 * anything: messages are not read or stored at this stage. The list is fetched live from Slack
 * through the backend, so it only ever shows channels the bot can really see.
 */
export function SlackChannelsDialog({ open, onOpenChange, workspaceId, teamName, onReauthorize, reauthorizing }: Props) {
  const channels = useSlackChannels(workspaceId, open);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const [dirty, setDirty] = useState(false);

  function requestClose() {
    if (dirty) {
      setConfirmDiscard(true);
      return;
    }
    onOpenChange(false);
  }

  function discard() {
    setConfirmDiscard(false);
    setDirty(false);
    onOpenChange(false);
  }

  const failure = channels.isError ? describeChannelsError(channels.error) : null;

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (next) onOpenChange(true);
        else requestClose();
      }}
    >
      <DialogContent className="max-w-xl">
        <DialogHeader>
          <DialogTitle>Manage Slack channels</DialogTitle>
          <DialogDescription>
            Choose the channels in{" "}
            <span className="font-medium text-foreground [overflow-wrap:anywhere]">{teamName}</span> that Lumora
            should use. This only saves your choice: no messages are imported yet.
          </DialogDescription>
        </DialogHeader>

        {channels.isPending && !channels.isError ? (
          <div role="status" aria-label="Loading Slack channels" className="space-y-2">
            <Skeleton className="h-9 w-full" />
            <Skeleton className="h-14 w-full" />
            <Skeleton className="h-14 w-full" />
            <Skeleton className="h-14 w-full" />
          </div>
        ) : failure ? (
          <EmptyState
            icon={TriangleAlert}
            title="Couldn’t load channels"
            description={failure.message}
            className="py-8"
            action={
              failure.reauthorize ? (
                <Button onClick={onReauthorize} loading={reauthorizing}>
                  Reauthorize Slack
                </Button>
              ) : (
                <Button onClick={() => void channels.refetch()} loading={channels.isFetching}>
                  Try again
                </Button>
              )
            }
          />
        ) : channels.data ? (
          <ChannelPicker
            data={channels.data}
            workspaceId={workspaceId}
            confirmDiscard={confirmDiscard}
            onDirtyChange={setDirty}
            onKeepEditing={() => setConfirmDiscard(false)}
            onDiscard={discard}
            onRequestClose={requestClose}
            onSaved={() => {
              setDirty(false);
              onOpenChange(false);
            }}
            onReauthorize={onReauthorize}
            reauthorizing={reauthorizing}
          />
        ) : null}

        {(channels.isPending || failure) && (
          <DialogFooter>
            <Button variant="outline" onClick={requestClose}>
              Close
            </Button>
          </DialogFooter>
        )}
      </DialogContent>
    </Dialog>
  );
}

interface PickerProps {
  data: SlackChannelsResponse;
  workspaceId: string;
  confirmDiscard: boolean;
  onDirtyChange: (dirty: boolean) => void;
  onKeepEditing: () => void;
  onDiscard: () => void;
  onRequestClose: () => void;
  onSaved: () => void;
  onReauthorize: () => void;
  reauthorizing: boolean;
}

function ChannelPicker({
  data,
  workspaceId,
  confirmDiscard,
  onDirtyChange,
  onKeepEditing,
  onDiscard,
  onRequestClose,
  onSaved,
  onReauthorize,
  reauthorizing,
}: PickerProps) {
  const save = useSaveSlackChannels();
  const initial = useMemo(() => new Set(data.channels.filter((c) => c.selected).map((c) => c.id)), [data]);
  const [draft, setDraft] = useState<Set<string>>(() => new Set(initial));
  const [query, setQuery] = useState("");
  const [error, setError] = useState<string | null>(null);

  const q = query.trim().toLowerCase();
  const visible = useMemo(
    () =>
      q === ""
        ? data.channels
        : data.channels.filter((c) =>
            [c.name, c.topic, c.purpose].some((field) => field.toLowerCase().includes(q)),
          ),
    [data.channels, q],
  );

  const changed = draft.size !== initial.size || [...draft].some((id) => !initial.has(id));
  // Saved channels Slack no longer lists are dropped by a save, so that alone is worth saving.
  const stale = data.unavailable_selected.length;
  const canSave = (changed || stale > 0) && !save.isPending;

  function update(next: Set<string>) {
    setDraft(next);
    setError(null);
    onDirtyChange(next.size !== initial.size || [...next].some((id) => !initial.has(id)));
  }

  function toggle(id: string) {
    const next = new Set(draft);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    update(next);
  }

  async function submit() {
    setError(null);
    try {
      const result = await save.mutateAsync({ workspaceId, channelIds: [...draft] });
      toast.success(
        result.count === 0
          ? "Slack channel selection cleared"
          : `Saved ${result.count} Slack channel${result.count === 1 ? "" : "s"}`,
      );
      if (result.removed_documents > 0) {
        toast.info(
          `Removed ${result.removed_documents} imported thread${result.removed_documents === 1 ? "" : "s"} from deselected channels`,
        );
      }
      if (result.cleanup_pending) {
        toast.error("Some imported threads couldn’t be removed yet. They’ll be removed on the next import.");
      }
      onSaved();
    } catch (err) {
      setError(describeChannelsError(err).message);
    }
  }

  const missingPrivate = data.missing_scopes.includes("groups:read");

  return (
    <div className="grid gap-3">
      {missingPrivate && (
        <div role="status" className="flex flex-col gap-2 rounded-lg border px-3.5 py-3 text-sm sm:flex-row sm:items-center sm:justify-between">
          <p>
            Private channels aren’t available yet. Reauthorize Slack so Lumora can discover the private
            channels it has been added to.
          </p>
          <Button size="sm" variant="outline" onClick={onReauthorize} loading={reauthorizing}>
            Reauthorize Slack
          </Button>
        </div>
      )}
      {stale > 0 && (
        <p role="status" className="rounded-lg border px-3.5 py-3 text-sm">
          {stale === 1 ? "1 saved channel is" : `${stale} saved channels are`} no longer available in Slack (archived,
          deleted or no longer accessible) and will be removed when you save.
        </p>
      )}
      {data.truncated && (
        <p role="status" className="rounded-lg border px-3.5 py-3 text-sm">
          This workspace has more channels than Lumora lists at once, so some aren’t shown.
        </p>
      )}

      {data.channels.length === 0 ? (
        <EmptyState
          icon={Hash}
          title="No channels found"
          description="Lumora can’t see any channels in this Slack workspace yet. Private channels appear once Lumora has been added to them."
          className="py-8"
        />
      ) : (
        <>
          <div className="relative">
            <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" aria-hidden />
            <Input
              type="search"
              aria-label="Search channels"
              placeholder="Search channels"
              className="pl-9"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
            <p aria-live="polite" className="text-muted-foreground">
              {draft.size} of {data.channels.length} selected
            </p>
            <div className="flex gap-1.5">
              <Button
                size="sm"
                variant="ghost"
                disabled={visible.length === 0}
                onClick={() => update(new Set([...draft, ...visible.map((c) => c.id)]))}
              >
                {q ? "Select matching" : "Select all"}
              </Button>
              <Button size="sm" variant="ghost" disabled={draft.size === 0} onClick={() => update(new Set())}>
                Clear selection
              </Button>
            </div>
          </div>

          {visible.length === 0 ? (
            <p className="rounded-lg border border-dashed px-4 py-6 text-center text-sm text-muted-foreground">
              No channels match “{query.trim()}”.
            </p>
          ) : (
            <ul aria-label="Slack channels" className="max-h-[45vh] space-y-1.5 overflow-y-auto pr-1">
              {visible.map((channel) => {
                const checked = draft.has(channel.id);
                const nameId = `slack-ch-${channel.id}-name`;
                const detailId = `slack-ch-${channel.id}-detail`;
                const detail = channel.topic || channel.purpose;
                return (
                  <li key={channel.id}>
                    <label
                      className={
                        "flex cursor-pointer items-start gap-3 rounded-lg border px-3 py-2.5 transition-colors hover:bg-accent/50 " +
                        (checked ? "border-ring/60 bg-accent/40" : "")
                      }
                    >
                      <input
                        type="checkbox"
                        className="mt-1 size-4 shrink-0 accent-[var(--color-primary,currentColor)]"
                        checked={checked}
                        onChange={() => toggle(channel.id)}
                        aria-labelledby={nameId}
                        aria-describedby={detail ? detailId : undefined}
                      />
                      <span className="min-w-0 flex-1 space-y-0.5">
                        <span className="flex flex-wrap items-center gap-2">
                          <span className="inline-flex items-center gap-1 text-sm font-medium">
                            {channel.is_private ? (
                              <Lock className="size-3.5 text-muted-foreground" aria-hidden />
                            ) : (
                              <Hash className="size-3.5 text-muted-foreground" aria-hidden />
                            )}
                            <span id={nameId} className="[overflow-wrap:anywhere]">
                              {channel.name}
                            </span>
                          </span>
                          <Badge variant="outline">{channel.is_private ? "Private" : "Public"}</Badge>
                          {channel.num_members !== null && (
                            <span className="text-xs text-muted-foreground">
                              {channel.num_members} {channel.num_members === 1 ? "member" : "members"}
                            </span>
                          )}
                        </span>
                        {detail && (
                          <span id={detailId} className="line-clamp-2 block text-xs text-muted-foreground">
                            {detail}
                          </span>
                        )}
                      </span>
                    </label>
                  </li>
                );
              })}
            </ul>
          )}
        </>
      )}

      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}

      {confirmDiscard && (
        <div role="alertdialog" aria-label="Discard unsaved changes" className="flex flex-col gap-2 rounded-lg border border-destructive/40 px-3.5 py-3 text-sm sm:flex-row sm:items-center sm:justify-between">
          <p>You have unsaved changes. Discard them?</p>
          <div className="flex gap-2">
            <Button size="sm" variant="outline" onClick={onKeepEditing}>
              Keep editing
            </Button>
            <Button size="sm" variant="destructive" onClick={onDiscard}>
              Discard changes
            </Button>
          </div>
        </div>
      )}

      <DialogFooter>
        <Button variant="outline" onClick={onRequestClose} disabled={save.isPending}>
          Cancel
        </Button>
        <Button onClick={() => void submit()} disabled={!canSave} loading={save.isPending}>
          Save selection
        </Button>
      </DialogFooter>
    </div>
  );
}
