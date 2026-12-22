import { vi } from "vitest";
import type {
  ChatMessage,
  ConnectorResponse,
  DocumentResponse,
  DocumentStatus,
  SearchSource,
  SlackChannel,
  SlackSyncRun,
  UserResponse,
  WorkspaceResponse,
} from "@/types/api";
import { apiError, json, USER } from "./helpers";

export const uuid = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;

export function workspace(n: number, name: string, userId = USER.id, createdAt?: string): WorkspaceResponse {
  return {
    id: uuid(n),
    user_id: userId,
    name,
    created_at: createdAt ?? `2026-10-${String(n).padStart(2, "0")}T10:00:00+00:00`,
  };
}

export function document(
  n: number,
  workspaceN: number,
  filename: string,
  status: DocumentStatus = "Indexed",
  overrides: Partial<DocumentResponse> = {},
): DocumentResponse {
  return {
    id: uuid(1000 + n),
    workspace_id: uuid(workspaceN),
    filename,
    file_type: filename.split(".").pop() ?? "txt",
    file_size: 2048,
    status,
    chunk_count: status === "Indexed" ? 3 : 0,
    uploaded_at: `2026-10-${String(n).padStart(2, "0")}T12:00:00+00:00`,
    ...overrides,
  };
}

export function source(n: number, filename: string, overrides: Partial<SearchSource> = {}): SearchSource {
  return {
    chunk_id: uuid(7000 + n),
    document_id: uuid(1000 + n),
    filename,
    source: filename.split(".").pop() ?? "txt",
    chunk_index: n,
    score: 0.5,
    content: `Excerpt from ${filename}`,
    ...overrides,
  };
}

export function connector(
  n: number,
  workspaceN: number,
  repo: string,
  overrides: Partial<ConnectorResponse> = {},
): ConnectorResponse {
  return {
    id: uuid(6000 + n),
    workspace_id: uuid(workspaceN),
    type: "github",
    connection_name: repo,
    github_repo: repo,
    drive_account_email: null,
    drive_root_folder_id: null,
    last_synced: null,
    active: true,
    ...overrides,
  };
}

export interface SeedConversation {
  id: string;
  user_id: string;
  title: string | null;
  created_at: string;
  messages: ChatMessage[];
}

export function conversation(
  n: number,
  turns: Array<[question: string, answer: string]>,
  userId = USER.id,
  createdAt?: string,
): SeedConversation {
  const created = createdAt ?? `2026-10-${String(n).padStart(2, "0")}T09:00:00+00:00`;
  return {
    id: uuid(8000 + n),
    user_id: userId,
    title: null,
    created_at: created,
    messages: turns.flatMap(([question, answer], index) => [
      { id: uuid(9000 + n * 100 + index * 2), role: "user", content: question, created_at: created },
      { id: uuid(9000 + n * 100 + index * 2 + 1), role: "assistant", content: answer, created_at: created },
    ]),
  };
}

export interface Call {
  method: string;
  path: string;
  query: URLSearchParams;
  body: unknown;
  /** Multipart body, for uploads. */
  form?: FormData;
  authorization?: string;
  headers: Record<string, string>;
}

const ALLOWED_TYPES = ["pdf", "docx", "txt", "md"];

/**
 * In-memory stand-in for the FastAPI backend, mirroring behaviour read from the real routers
 * (workspace and document): owner-scoped queries, unordered lists, name rules, 404 for missing or
 * foreign resources, upload validation order (workspace, type, size), and reindex that completes
 * inside the request. This is a mock, not the real server.
 */
export function createFakeBackend(options: {
  workspaces?: WorkspaceResponse[];
  documents?: DocumentResponse[];
  conversations?: SeedConversation[];
  connectors?: ConnectorResponse[];
  /** Maps an access token to the user it belongs to. Default: any token is USER. */
  users?: Record<string, UserResponse>;
} = {}) {
  const state = {
    workspaces: [...(options.workspaces ?? [])],
    documents: [...(options.documents ?? [])],
    conversations: [...(options.conversations ?? [])],
    connectors: (options.connectors ?? []).map((c) => ({ ...c })),
    calls: [] as Call[],
    down: false,
    maxUploadBytes: 20 * 1024 * 1024,
    /** Document ids whose reindex should fail with 422 INGESTION_FAILED. */
    failReindex: new Set<string>(),
    /** Awaited before a reindex / upload completes, so tests can observe in-flight states. */
    reindexGate: null as null | (() => Promise<void>),
    uploadGate: null as null | (() => Promise<void>),
    /** A Processing document becomes Indexed after this many list requests. */
    indexedAfterListCalls: {} as Record<string, number>,
    /** Return a Response to override the next matching request. */
    override: null as null | ((call: Call) => Response | null),
    nextId: 100,
    nextDocId: 5000,
    /** Held before a chat answer is returned, so tests can observe the in-flight state. */
    chatGate: null as null | (() => Promise<void>),
    /** Produces the answer (and sources) for a chat request. */
    chatAnswer: ((query: string): { answer: string; sources: SearchSource[] } => ({
      answer: `Answer to: ${query}`,
      sources: [],
    })) as (query: string, body: Record<string, unknown>) => { answer: string; sources: SearchSource[] },
    /** Held before a search returns, so tests can observe the in-flight state. */
    searchGate: null as null | (() => Promise<void>),
    /** Produces the passages for a search request. */
    searchResults: ((): SearchSource[] => [
      source(1, "alpha.pdf", { chunk_index: 2, score: 0.8731, content: "Alpha passage about authentication." }),
      source(2, "beta.md", { chunk_index: 0, score: 0.4123, content: "Beta passage." }),
    ]) as (body: Record<string, unknown>) => SearchSource[],
    /** The only GitHub token the fake accepts. */
    validGitHubToken: "ghp_valid",
    /** Held before a connect finishes, so tests can observe the in-flight state. */
    connectGate: null as null | (() => Promise<void>),
    /** Held before a sync finishes, so tests can observe the in-flight state. */
    syncGate: null as null | (() => Promise<void>),
    /** Slack connection per workspace id; absent = not connected. */
    slack: {} as Record<
      string,
      {
        connector_id: string;
        team_id: string;
        team_name: string;
        scopes: string[];
        connected_at: string;
        missing_scopes?: string[];
        private_channels_available?: boolean;
        missing_history_scopes?: string[];
      }
    >,
    /** What Slack currently lists per Lumora workspace id (the fake never returns more than this). */
    slackChannels: {} as Record<string, SlackChannel[]>,
    /** Saved channel ids per Lumora workspace id. */
    slackSelected: {} as Record<string, string[]>,
    /** Held before the channel list returns, so tests can observe the loading state. */
    slackChannelsGate: null as null | (() => Promise<void>),
    /** Held before a Slack disconnect finishes, so tests can observe the in-flight state. */
    slackDisconnectGate: null as null | (() => Promise<void>),
    /** What a Slack disconnect reports for token revocation. */
    slackTokenRevoked: true,
    /** Latest Slack import run per Lumora workspace id (what GET /slack/sync/status reports). */
    slackRun: {} as Record<string, SlackSyncRun | null>,
    /** Threads imported per workspace id. */
    slackImported: {} as Record<string, number>,
    /** If set, POST /slack/sync answers with this error instead of queueing a run. */
    slackSyncStartError: null as null | { status: number; code: string; message: string },
    /** Mutates the run each time the status is read, to simulate progress. */
    slackRunTick: null as null | ((workspaceId: string, run: SlackSyncRun) => void),
    nextConnectorId: 6500,
    nextConversationId: 8500,
    nextMessageId: 20000,
  };

  const userFor = (authorization?: string): UserResponse | null => {
    const token = authorization?.replace(/^Bearer /, "");
    if (!token) return null;
    return options.users ? (options.users[token] ?? null) : USER;
  };

  const validName = (raw: unknown): string | null => {
    if (typeof raw !== "string") return null;
    const name = raw.trim();
    const length = [...name].length;
    return length >= 1 && length <= 100 ? name : null;
  };

  const handle = async (call: Call): Promise<Response> => {
    const forced = state.override?.(call);
    if (forced) return forced;

    const user = userFor(call.authorization);
    if (!user) return apiError(401, "UNAUTHORIZED", "Invalid or expired authentication token");

    if (call.path === "/api/v1/auth/me") return json(200, user);

    const mine = () => state.workspaces.filter((w) => w.user_id === user.id);
    const ownsWorkspace = (id: string) => mine().some((w) => w.id === id);
    const ownedDocument = (id: string) =>
      state.documents.find((d) => d.id === id && ownsWorkspace(d.workspace_id));
    const idMatch = call.path.match(/^\/api\/v1\/workspaces\/([^/]+)$/);

    if (call.path === "/api/v1/workspaces" && call.method === "GET") return json(200, mine());

    if (call.path === "/api/v1/workspaces" && call.method === "POST") {
      const name = validName((call.body as { name?: unknown })?.name);
      if (name === null) return apiError(422, "VALIDATION_ERROR", "Invalid request");
      const created = workspace(state.nextId++, name, user.id, new Date().toISOString());
      state.workspaces.push(created);
      return json(201, created);
    }

    if (idMatch) {
      const id = idMatch[1];
      const target = mine().find((w) => w.id === id);
      if (call.method === "PATCH") {
        const name = validName((call.body as { name?: unknown })?.name);
        if (name === null) return apiError(422, "VALIDATION_ERROR", "Invalid request");
        if (!target) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
        target.name = name;
        return json(200, target);
      }
      if (call.method === "DELETE") {
        if (!target) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
        state.workspaces = state.workspaces.filter((w) => w.id !== id);
        state.documents = state.documents.filter((d) => d.workspace_id !== id);
        return json(200, { message: "Workspace deleted successfully" });
      }
    }

    // ---- slack (OAuth foundation; no tokens ever appear here) ----
    if (call.path === "/api/v1/connectors/slack/status" && call.method === "GET") {
      const workspaceId = call.query.get("workspace_id") ?? "";
      if (!ownsWorkspace(workspaceId)) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      const connection = state.slack[workspaceId];
      return json(
        200,
        connection
          ? {
              connected: true,
              missing_scopes: [],
              private_channels_available: true,
              missing_history_scopes: [],
              ...connection,
              selected_channel_count: (state.slackSelected[workspaceId] ?? []).length,
            }
          : {
              connected: false, connector_id: null, team_id: null, team_name: null, scopes: [], connected_at: null,
              missing_scopes: [], private_channels_available: false, selected_channel_count: 0, missing_history_scopes: [],
            },
      );
    }
    if (call.path === "/api/v1/connectors/slack/channels" && call.method === "GET") {
      const workspaceId = call.query.get("workspace_id") ?? "";
      if (!ownsWorkspace(workspaceId)) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      const connection = state.slack[workspaceId];
      if (!connection) return apiError(404, "SLACK_NOT_CONNECTED", "Slack is not connected for this workspace");
      if (state.slackChannelsGate) await state.slackChannelsGate();
      const saved = new Set(state.slackSelected[workspaceId] ?? []);
      const listed = state.slackChannels[workspaceId] ?? [];
      const listedIds = new Set(listed.map((c) => c.id));
      return json(200, {
        channels: listed.map((c) => ({ ...c, selected: saved.has(c.id) })),
        unavailable_selected: [...saved]
          .filter((id) => !listedIds.has(id))
          .map((id) => ({ id, name: `gone-${id.toLowerCase()}`, is_private: false })),
        private_channels_available: connection.private_channels_available ?? true,
        missing_scopes: connection.missing_scopes ?? [],
        truncated: false,
      });
    }
    if (call.path === "/api/v1/connectors/slack/channels/selection" && call.method === "PUT") {
      const body = call.body as { workspace_id?: string; channel_ids?: string[] };
      const workspaceId = String(body?.workspace_id ?? "");
      if (!ownsWorkspace(workspaceId)) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      const listed = state.slackChannels[workspaceId] ?? [];
      const ids = [...new Set(body.channel_ids ?? [])];
      if (ids.some((id) => !listed.some((c) => c.id === id))) {
        return apiError(422, "SLACK_CHANNEL_NOT_ACCESSIBLE", "Some selected channels are not available to Lumora.");
      }
      state.slackSelected[workspaceId] = ids;
      const selected = listed
        .filter((c) => ids.includes(c.id))
        .map((c) => ({ id: c.id, name: c.name, is_private: c.is_private, topic: c.topic, purpose: c.purpose, num_members: c.num_members }));
      return json(200, { selected, count: selected.length, removed_documents: 0, cleanup_pending: false });
    }
    if (call.path === "/api/v1/connectors/slack/sync" && call.method === "POST") {
      const workspaceId = String((call.body as { workspace_id?: unknown })?.workspace_id ?? "");
      if (!ownsWorkspace(workspaceId)) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      if (!state.slack[workspaceId]) return apiError(404, "SLACK_NOT_CONNECTED", "Slack is not connected for this workspace");
      if (state.slackSyncStartError) {
        const e = state.slackSyncStartError;
        return apiError(e.status, e.code, e.message);
      }
      const current = state.slackRun[workspaceId];
      if (current?.active) return apiError(409, "SLACK_SYNC_ALREADY_RUNNING", "An import is already running.");
      const run = slackRun({
        id: `run-${state.nextConnectorId++}`,
        status: "queued",
        active: true,
        channels_total: (state.slackSelected[workspaceId] ?? []).length,
      });
      state.slackRun[workspaceId] = run;
      return json(202, run);
    }
    if (call.path === "/api/v1/connectors/slack/sync/status" && call.method === "GET") {
      const workspaceId = call.query.get("workspace_id") ?? "";
      if (!ownsWorkspace(workspaceId)) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      if (!state.slack[workspaceId]) return apiError(404, "SLACK_NOT_CONNECTED", "Slack is not connected for this workspace");
      const run = state.slackRun[workspaceId] ?? null;
      if (run && state.slackRunTick) state.slackRunTick(workspaceId, run);
      return json(200, {
        run,
        documents_imported: state.slackImported[workspaceId] ?? 0,
        selected_channel_count: (state.slackSelected[workspaceId] ?? []).length,
      });
    }
    if (call.path === "/api/v1/connectors/slack/authorize" && call.method === "POST") {
      const workspaceId = String((call.body as { workspace_id?: unknown })?.workspace_id ?? "");
      if (!ownsWorkspace(workspaceId)) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      return json(200, {
        authorization_url: `https://slack.com/oauth/v2/authorize?client_id=1.2&scope=channels%3Aread&state=fake-state-${workspaceId}`,
        expires_in: 600,
      });
    }
    const slackDisconnect = call.path.match(/^\/api\/v1\/connectors\/slack\/([^/]+)$/);
    if (slackDisconnect && call.method === "DELETE") {
      const entry = Object.entries(state.slack).find(
        ([workspaceId, c]) => c.connector_id === slackDisconnect[1] && ownsWorkspace(workspaceId),
      );
      if (!entry) return apiError(404, "CONNECTOR_NOT_FOUND", "Connector not found");
      if (state.slackDisconnectGate) await state.slackDisconnectGate();
      delete state.slack[entry[0]];
      delete state.slackSelected[entry[0]];
      delete state.slackRun[entry[0]];
      delete state.slackImported[entry[0]];
      return json(200, { disconnected: true, token_revoked: state.slackTokenRevoked });
    }

    // ---- documents ----
    if (call.path === "/api/v1/documents" && call.method === "GET") {
      const workspaceId = call.query.get("workspace_id") ?? "";
      if (!ownsWorkspace(workspaceId)) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      const listed = state.documents.filter((d) => d.workspace_id === workspaceId);
      const snapshot = listed.map((d) => ({ ...d })); // what this request sees
      for (const d of listed) {
        const remaining = state.indexedAfterListCalls[d.id];
        if (d.status === "Processing" && remaining !== undefined) {
          if (remaining <= 1) {
            d.status = "Indexed";
            d.chunk_count = 5;
            delete state.indexedAfterListCalls[d.id];
          } else {
            state.indexedAfterListCalls[d.id] = remaining - 1;
          }
        }
      }
      return json(200, snapshot);
    }

    if (call.path === "/api/v1/documents/upload" && call.method === "POST") {
      const workspaceId = String(call.form?.get("workspace_id") ?? "");
      const file = call.form?.get("file");
      if (!ownsWorkspace(workspaceId)) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      if (!(file instanceof File)) return apiError(422, "VALIDATION_ERROR", "Invalid request");
      const extension = file.name.includes(".") ? file.name.split(".").pop()!.toLowerCase() : "";
      if (!ALLOWED_TYPES.includes(extension)) {
        return apiError(415, "UNSUPPORTED_FILE_TYPE", `Unsupported file extension: .${extension}`);
      }
      if (file.size > state.maxUploadBytes) {
        return apiError(
          413,
          "FILE_TOO_LARGE",
          `File exceeds the maximum allowed size of ${state.maxUploadBytes} bytes`,
        );
      }
      const created: DocumentResponse = {
        id: uuid(state.nextDocId++),
        workspace_id: workspaceId,
        filename: file.name,
        file_type: extension,
        file_size: file.size,
        status: "Uploaded",
        chunk_count: 0,
        uploaded_at: new Date().toISOString(),
      };
      state.documents.push(created);
      return json(201, created);
    }

    const docMatch = call.path.match(/^\/api\/v1\/documents\/([^/]+)(\/reindex)?$/);
    if (docMatch) {
      const target = ownedDocument(docMatch[1]);
      if (!target) return apiError(404, "DOCUMENT_NOT_FOUND", "Document not found");
      if (docMatch[2] && call.method === "POST") {
        await state.reindexGate?.();
        if (state.failReindex.has(target.id)) {
          target.status = "Failed";
          return apiError(422, "INGESTION_FAILED", "Document processing failed");
        }
        target.status = "Indexed";
        target.chunk_count = 3;
        return json(200, target);
      }
      if (!docMatch[2] && call.method === "GET") return json(200, target);
      if (!docMatch[2] && call.method === "DELETE") {
        state.documents = state.documents.filter((d) => d.id !== target.id);
        return json(200, { message: "Document deleted successfully" });
      }
    }

    // ---- connectors ----
    const mineConnectors = () => state.connectors.filter((c) => ownsWorkspace(c.workspace_id));
    const githubTokenProblem = (token: unknown): Response | null =>
      token === state.validGitHubToken
        ? null
        : apiError(400, "INVALID_GITHUB_CREDENTIALS", "Invalid or expired GitHub token");

    if (call.path === "/api/v1/connectors" && call.method === "GET") {
      const workspaceId = call.query.get("workspace_id") ?? "";
      if (!ownsWorkspace(workspaceId)) return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      return json(200, mineConnectors().filter((c) => c.workspace_id === workspaceId));
    }

    if (call.path === "/api/v1/connectors/github" && call.method === "POST") {
      const body = (call.body ?? {}) as Record<string, unknown>;
      if (!ownsWorkspace(String(body.workspace_id))) {
        return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      }
      const repo = typeof body.repo_full_name === "string" ? body.repo_full_name.trim() : "";
      if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo) || typeof body.github_token !== "string") {
        return apiError(422, "VALIDATION_ERROR", "Invalid request");
      }
      const problem = githubTokenProblem(body.github_token);
      if (problem) return problem;
      if (repo.includes("missing")) {
        return apiError(404, "GITHUB_REPOSITORY_NOT_FOUND", `Repository '${repo}' was not found or is not accessible`);
      }
      await state.connectGate?.();
      const created = connector(state.nextConnectorId++, 0, repo, {
        workspace_id: String(body.workspace_id),
        connection_name: typeof body.connection_name === "string" && body.connection_name ? body.connection_name : repo,
      });
      state.connectors.push(created);
      return json(201, created);
    }

    const connectorMatch = call.path.match(/^\/api\/v1\/connectors\/([^/]+)(\/sync)?$/);
    if (connectorMatch) {
      const target = mineConnectors().find((c) => c.id === connectorMatch[1]);
      if (!target) return apiError(404, "CONNECTOR_NOT_FOUND", "Connector not found");
      if (connectorMatch[2] && call.method === "POST") {
        if (!target.github_repo) {
          return apiError(400, "CONNECTOR_MISSING_REPOSITORY", "Connector has no stored repository - reconnect it");
        }
        const problem = githubTokenProblem((call.body as { github_token?: unknown } | undefined)?.github_token);
        if (problem) return problem;
        await state.syncGate?.();
        // Like the real sync: imports files through the normal pipeline, so they appear as indexed documents.
        for (const path of ["docs/README.md", "docs/guide.md"]) {
          state.documents.push({
            id: uuid(state.nextDocId++),
            workspace_id: target.workspace_id,
            filename: path,
            file_type: "md",
            file_size: 1200,
            status: "Indexed",
            chunk_count: 4,
            uploaded_at: new Date().toISOString(),
          });
        }
        target.last_synced = new Date().toISOString();
        return json(200, {
          connector_id: target.id,
          repository: target.github_repo,
          files_discovered: 3,
          files_added: 2,
          files_updated: 0,
          files_deleted: 0,
          files_unchanged: 1,
          files_skipped: 0,
          status: "completed",
        });
      }
      if (!connectorMatch[2] && call.method === "DELETE") {
        // Documents already imported are kept, as in the backend (connector_id becomes NULL).
        state.connectors = state.connectors.filter((c) => c.id !== target.id);
        return new Response(null, { status: 204 });
      }
    }

    // ---- search ----
    if (call.path === "/api/v1/search" && call.method === "POST") {
      const body = (call.body ?? {}) as Record<string, unknown>;
      if (!ownsWorkspace(String(body.workspace_id))) {
        return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      }
      const topK = body.top_k === undefined ? 5 : body.top_k;
      if (typeof topK !== "number" || !Number.isInteger(topK) || topK < 1 || topK > 50) {
        return apiError(422, "VALIDATION_ERROR", "Invalid request");
      }
      if (typeof body.query !== "string" || !body.query.trim()) {
        return apiError(400, "INVALID_SEARCH_REQUEST", "query must be a non-empty string");
      }
      await state.searchGate?.();
      let sources = state.searchResults(body);
      if (typeof body.document_id === "string") {
        sources = sources.filter((s) => s.document_id === body.document_id);
      }
      return json(200, {
        query: body.query.trim().replace(/\s+/g, " "),
        context: "[1] assembled context text",
        sources: sources.slice(0, topK),
      });
    }

    // ---- chat ----
    const mineConversations = () => state.conversations.filter((c) => c.user_id === user.id);
    const chatMatch = call.path.match(/^\/api\/v1\/chat\/([^/]+)$/);

    if (call.path === "/api/v1/chat" && call.method === "POST") {
      const body = (call.body ?? {}) as Record<string, unknown>;
      if (!ownsWorkspace(String(body.workspace_id))) {
        return apiError(404, "WORKSPACE_NOT_FOUND", "Workspace not found");
      }
      let target = body.conversation_id
        ? mineConversations().find((c) => c.id === body.conversation_id)
        : undefined;
      if (body.conversation_id && !target) {
        return apiError(404, "CONVERSATION_NOT_FOUND", "Conversation not found");
      }
      if (typeof body.query !== "string" || !body.query.trim()) {
        return apiError(400, "INVALID_CHAT_REQUEST", "query must be a non-empty string");
      }
      await state.chatGate?.();
      const query = body.query.trim();
      const { answer, sources } = state.chatAnswer(query, body);
      if (!target) {
        target = {
          id: uuid(state.nextConversationId++),
          user_id: user.id,
          title: null,
          created_at: new Date().toISOString(),
          messages: [],
        };
        state.conversations.push(target);
      }
      const now = new Date().toISOString();
      target.messages.push(
        { id: uuid(state.nextMessageId++), role: "user", content: query, created_at: now },
        { id: uuid(state.nextMessageId++), role: "assistant", content: answer, created_at: now },
      );
      return json(200, { answer, query: query.toLowerCase(), conversation_id: target.id, sources });
    }

    if (call.path === "/api/v1/chat/history" && call.method === "GET") {
      return json(
        200,
        [...mineConversations()]
          .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))
          .map(({ id, title, created_at }) => ({ id, title, created_at })),
      );
    }

    if (chatMatch) {
      const found = mineConversations().find((c) => c.id === chatMatch[1]);
      if (!found) return apiError(404, "CONVERSATION_NOT_FOUND", "Conversation not found");
      if (call.method === "GET") {
        return json(200, { id: found.id, title: found.title, created_at: found.created_at, messages: found.messages });
      }
      if (call.method === "DELETE") {
        state.conversations = state.conversations.filter((c) => c.id !== found.id);
        return new Response(null, { status: 204 }); // the real endpoint returns no body
      }
    }

    throw new Error(`Unhandled request: ${call.method} ${call.path}`);
  };

  const buildCall = (
    method: string,
    rawUrl: string,
    headers: Record<string, string>,
    extra: { body?: unknown; form?: FormData } = {},
  ): Call => {
    const url = new URL(rawUrl);
    return {
      method,
      path: url.pathname,
      query: url.searchParams,
      body: extra.body,
      form: extra.form,
      authorization: headers.Authorization,
      headers,
    };
  };

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const path = new URL(String(input)).pathname;
    // "down" simulates an outage that starts after sign-in (restoring a session is tested separately).
    if (state.down && path !== "/api/v1/auth/me") throw new TypeError("Failed to fetch");
    const call = buildCall(init.method ?? "GET", String(input), (init.headers ?? {}) as Record<string, string>, {
      body: typeof init.body === "string" ? JSON.parse(init.body) : undefined,
    });
    state.calls.push(call);
    return handle(call);
  });
  vi.stubGlobal("fetch", fetchMock);

  /** Minimal XMLHttpRequest that routes uploads into the fake backend and reports progress. */
  class FakeXhr {
    upload: { onprogress: ((event: { lengthComputable: boolean; loaded: number; total: number }) => void) | null } = {
      onprogress: null,
    };
    onload: (() => void) | null = null;
    onerror: (() => void) | null = null;
    onabort: (() => void) | null = null;
    status = 0;
    responseText = "";
    private method = "GET";
    private url = "";
    private headers: Record<string, string> = {};
    private aborted = false;

    open(method: string, url: string) {
      this.method = method;
      this.url = url;
    }
    setRequestHeader(name: string, value: string) {
      this.headers[name] = value;
    }
    abort() {
      this.aborted = true;
      this.onabort?.();
    }
    send(form: FormData) {
      void this.run(form);
    }
    private async run(form: FormData) {
      const call = buildCall(this.method, this.url, this.headers, { form });
      state.calls.push(call);
      if (state.down) {
        this.onerror?.();
        return;
      }
      await state.uploadGate?.();
      if (this.aborted) return;
      const file = form.get("file");
      const total = file instanceof File ? Math.max(file.size, 2) : 2;
      this.upload.onprogress?.({ lengthComputable: true, loaded: Math.floor(total / 2), total });
      this.upload.onprogress?.({ lengthComputable: true, loaded: total, total });
      const response = await handle(call);
      if (this.aborted) return;
      this.status = response.status;
      this.responseText = await response.text();
      this.onload?.();
    }
  }
  vi.stubGlobal("XMLHttpRequest", FakeXhr);

  return {
    state,
    callsTo: (method: string, path: string) =>
      state.calls.filter((c) => c.method === method && c.path === path),
  };
}


/** A Slack import run as the API returns it; tests override only what they care about. */
export function slackRun(overrides: Partial<SlackSyncRun> = {}): SlackSyncRun {
  return {
    id: "run-1",
    status: "completed",
    active: false,
    error_code: null,
    message: null,
    reauthorize: false,
    created_at: "2026-12-20T10:00:00+00:00",
    started_at: "2026-12-20T10:00:01+00:00",
    finished_at: "2026-12-20T10:00:09+00:00",
    channels_total: 1,
    channels_completed: 0,
    channels_failed: 0,
    threads_added: 0,
    threads_updated: 0,
    threads_unchanged: 0,
    threads_skipped: 0,
    threads_failed: 0,
    messages_seen: 0,
    documents_deleted: 0,
    channel_results: [],
    ...overrides,
  };
}
