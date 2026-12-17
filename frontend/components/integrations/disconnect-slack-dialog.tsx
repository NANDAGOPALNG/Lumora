"use client";

import { useRef, useState } from "react";
import { toast } from "sonner";
import { useDisconnectSlack } from "@/hooks/use-slack";
import { describeApiError } from "@/lib/api/errors";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";

interface Props {
  connectorId: string;
  workspaceId: string;
  teamName: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

export function DisconnectSlackDialog({ connectorId, workspaceId, teamName, open, onOpenChange }: Props) {
  const disconnect = useDisconnectSlack();
  const inFlight = useRef(false);
  const [error, setError] = useState<string | null>(null);

  function close() {
    setError(null);
    onOpenChange(false);
  }

  async function confirm() {
    if (inFlight.current) return; // never send a second request
    inFlight.current = true;
    setError(null);
    try {
      const result = await disconnect.mutateAsync({ connectorId, workspaceId });
      if (result.token_revoked) {
        toast.success(`Disconnected ${teamName} and revoked Lumora’s access`);
      } else {
        toast.success(
          `Disconnected ${teamName}. Slack couldn’t confirm the revocation, so you may also remove the Lumora app in Slack.`,
        );
      }
      close();
    } catch (err) {
      setError(describeApiError(err));
    } finally {
      inFlight.current = false;
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && disconnect.isPending) return;
        if (next) onOpenChange(true);
        else close();
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Disconnect Slack?</DialogTitle>
          <DialogDescription>
            This revokes Lumora’s access to{" "}
            <span className="font-medium text-foreground [overflow-wrap:anywhere]">{teamName}</span> and
            deletes the stored credentials. You can connect Slack again at any time.
          </DialogDescription>
        </DialogHeader>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <DialogFooter>
          <Button variant="outline" onClick={close} disabled={disconnect.isPending}>
            Cancel
          </Button>
          <Button variant="destructive" loading={disconnect.isPending} onClick={() => void confirm()}>
            Disconnect
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
