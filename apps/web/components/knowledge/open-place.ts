/** Open a document of a collection in the file viewer, at a place in it. The viewer stands beside a chat: the
 *  one in front, or a new one. */
import { showCenterSurface } from "@/lib/desktop/bridge/bridge-events";
import { placeFragment, type Place } from "@/lib/files/file-place";
import { openLocalFile } from "@/lib/files/open-local-file";
import { useSessionStore } from "@/lib/session-store";
import { openNewChat } from "@/lib/tabs/navigation/open-session";

export function openPlace(path: string, place: Place): void {
  const store = useSessionStore.getState();
  const chat = store.currentSessionId ?? store.activeChatKey ?? openNewChat();
  openLocalFile(path, chat, null, false, placeFragment(place));
  showCenterSurface();
}
