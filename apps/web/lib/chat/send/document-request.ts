/** Hands a message about a document from the file viewer to a conversation. */
import { addToDraft } from "@/lib/chat/add-to-draft";
import { sendFromOutside } from "@/lib/chat/send/send-queue";
import { useSessionStore } from "@/lib/session-store";
import { openNewChat } from "@/lib/tabs/navigation/open-session";

export type Delivered =
  /** Sent, or waiting its turn behind the reply that runs. */
  | "sent"
  /** Below what is typed in the conversation's message box. */
  | "added"
  /** In the message box of a new conversation, which is open now. */
  | "new";

/** Without a conversation the message waits in a new one of the file's project, where the user picks the model and sends it. */
export function deliverRequest(chat: string | null, projectId: string, message: string, how: "send" | "add"): Delivered {
  if (!chat) {
    const draft = openNewChat({ fresh: true });
    if (projectId) {
      useSessionStore.getState().setPendingProject(draft, projectId);
      window.dispatchEvent(new Event("project-changed"));
    }
    addToDraft(draft, message);
    return "new";
  }
  if (how === "send" && sendFromOutside(chat, message)) return "sent";
  addToDraft(chat, `${message}\n\n`);
  return "added";
}
