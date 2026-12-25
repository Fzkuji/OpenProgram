/** Opening the commands of the shown chat, or running one of them, from outside its chip: `/run`, the command list. */
import { useSessionStore } from "@/lib/session-store";

const EVENT = "op:project-commands";

/** `name`: run this one instead of showing the list. False when no composer shows the chat. */
export function openProjectCommands(name = ""): boolean {
  const store = useSessionStore.getState();
  const event = new CustomEvent(EVENT, { cancelable: true, detail: { name, chat: store.activeChatKey ?? store.currentSessionId } });
  return !window.dispatchEvent(event);
}

/** Answer the requests for `chat`, a conversation or an unsent chat. */
export function onOpenProjectCommands(chat: string | null, open: (name: string) => void): () => void {
  const listen = (event: Event) => {
    const { name, chat: wanted } = (event as CustomEvent<{ name: string; chat: string | null }>).detail;
    if (event.defaultPrevented || (wanted && chat && wanted !== chat)) return;
    event.preventDefault();
    open(name);
  };
  window.addEventListener(EVENT, listen);
  return () => window.removeEventListener(EVENT, listen);
}
