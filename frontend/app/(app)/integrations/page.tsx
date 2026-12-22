import type { Metadata } from "next";
import { IntegrationsView } from "@/components/integrations/integrations-view";
import { parseSlackCallback } from "@/lib/slack";

export const metadata: Metadata = { title: "Integrations" };

/** The Slack OAuth callback redirects here with `?slack=…`; it is read on the server and shown once. */
export default async function IntegrationsPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const params = await searchParams;
  const query = new URLSearchParams();
  for (const key of ["slack", "reason", "workspace_id"]) {
    const value = params[key];
    if (typeof value === "string") query.set(key, value);
  }
  return <IntegrationsView slackResult={parseSlackCallback(query.toString())} />;
}
