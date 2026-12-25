/**
 * The harnesses on the machine a conversation runs on: the `list_harnesses`
 * WebSocket action is forwarded to that machine like any action naming the
 * conversation; with no socket, `GET /api/harnesses` answers for this
 * computer.
 */
import { wsRequest } from "@/lib/net/ws/ws-request";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useSessionStore } from "@/lib/session-store";
import { MachineListingError, rememberAddedNames, type Harness } from "./harnesses";

export { harnessQueryKey } from "./harnesses";

/** After the conversation's messages: looking for the harnesses keeps its
 *  computer busy for a second or two, and the messages would wait for it. */
function messagesFirst(sessionId: string): Promise<void> {
  const reading = () => useSessionStore.getState().transcriptReadStatus[sessionId] === "loading";
  if (!reading()) return Promise.resolve();
  return new Promise((resolve) => {
    const done = () => { clearTimeout(timer); stop(); resolve(); };
    const timer = setTimeout(done, 5000);
    const stop = useSessionStore.subscribe(() => { if (!reading()) done(); });
  });
}

interface Listing {
  harnesses?: Harness[];
  machine_error?: string;
  machine_error_code?: string;
  machine_name?: string;
}

/** The project's machine was removed, is switched off, or carries no program's streams. */
function refused(reply: Listing): void {
  if (reply.machine_error) throw new MachineListingError(reply.machine_error, reply.machine_error_code, reply.machine_name);
}

/** The harnesses on the machine `sessionId` runs on (this computer without one).
 *  `projectId` names the project when its folder is on a WSL distribution or an
 *  SSH host: a new chat has no session that says so. `only` reads that one alone:
 *  the reading starts the agent, and a chat that runs in one needs no other. */
export async function listHarnesses(sessionId: string | null, projectId?: string, only?: string): Promise<Harness[]> {
  if (sessionId) await messagesFirst(sessionId);
  const reply = await wsRequest<Listing>(
    "list_harnesses", { ...chatOf(sessionId, projectId), ...(only ? { harness: only } : {}) }, "harnesses_list",
    // Reading Codex starts its app-server once: allow it the seconds that take,
    // and each reading of another machine a connection.
    { requestId: true }, projectId ? 90_000 : 30_000,
  );
  if (reply) refused(reply);
  if (reply?.harnesses) return listed(reply.harnesses);
  const query = new URLSearchParams({ ...(projectId ? { project_id: projectId } : {}), ...(only ? { harness: only } : {}) });
  const read = await jsonFetch<Listing>(`/api/harnesses${query.size ? `?${query}` : ""}`);
  refused(read);
  return listed(read.harnesses ?? []);
}

function listed(rows: Harness[]): Harness[] {
  rememberAddedNames(rows);
  return rows.map(normalized);
}

function chatOf(sessionId: string | null, projectId?: string) {
  return { ...(sessionId ? { session_id: sessionId } : {}), ...(projectId ? { project_id: projectId } : {}) };
}

function normalized(harness: Harness): Harness {
  return { ...harness, models: harness.models ?? [], agents: harness.agents ?? [] };
}

/** Ask an ACP agent on the machine `sessionId` runs on whether it is signed in and which
 *  models it has. No message is sent to it; it is started for as long as that takes. */
export async function checkHarness(sessionId: string | null, harness: string, projectId?: string): Promise<Harness | undefined> {
  const reply = await wsRequest<{ harness?: Harness }>(
    "check_harness", { harness, ...chatOf(sessionId, projectId) }, "harness_checked",
    { requestId: true }, 150_000,
  );
  // With no socket only this computer's own agents can be asked.
  if (!reply && projectId) return undefined;
  return checked(reply ?? await jsonFetch<{ harness?: Harness }>(`/api/harnesses/${encodeURIComponent(harness)}/check`, { method: "POST" }));
}

function checked(reply: { harness?: Harness }): Harness | undefined {
  return reply.harness ? normalized(reply.harness) : undefined;
}

export interface HarnessUpdate {
  ok: boolean;
  error?: string;
  output?: string;
  harness?: Harness;
}

/** Update `harness` on the machine `sessionId` runs on with the installer it
 *  came from (npm, Homebrew, `codex update`…); the reply carries it read again. */
export async function updateHarness(sessionId: string | null, harness: string): Promise<HarnessUpdate> {
  const reply = await wsRequest<HarnessUpdate>(
    "update_harness", { harness, ...(sessionId ? { session_id: sessionId } : {}) }, "harness_updated",
    { requestId: true }, 11 * 60_000,
  );
  const result = reply ?? await jsonFetch<HarnessUpdate>(
    `/api/harnesses/${encodeURIComponent(harness)}/update`, { method: "POST" },
  );
  return result.harness ? { ...result, harness: normalized(result.harness) } : result;
}
