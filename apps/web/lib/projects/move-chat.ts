import { wsRequest } from "@/lib/net/ws/ws-request";
import { useSessionStore } from "@/lib/session-store";

/** Moves a chat into another project. Its row names that project at once,
 *  and the one it was in again when the server refuses. */
export async function moveChatToProject(sessionId: string, projectId: string): Promise<{ ok: boolean; error?: string | null } | null> {
  const nameProject = (project_id: string | undefined) => {
    const { conversations, upsertConversation } = useSessionStore.getState();
    const row = conversations[sessionId];
    if (row) upsertConversation({ ...row, project_id });
  };
  const before = useSessionStore.getState().conversations[sessionId]?.project_id;
  nameProject(projectId);
  const reply = await wsRequest<{ ok: boolean; error?: string | null }>(
    "move_session_to_project", { session_id: sessionId, project_id: projectId }, "session_moved");
  if (reply?.ok) window.dispatchEvent(new Event("project-changed"));
  else nameProject(before);
  return reply;
}
