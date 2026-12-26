/** Prepares the conversation a link asks for (new-chat-link.ts): a new chat in its project, with its
 *  model and its text in the message box. The text is never sent from here. */
import { useFunctions } from "@/lib/abilities/functions-store";
import { pickBranchModel } from "@/lib/agents/model-pick";
import { updatePendingAgentModel } from "@/lib/agents/start-conversation";
import { queueComposerPrompt } from "@/lib/chat/composer-inbox";
import { showCenterSurface } from "@/lib/desktop/bridge/bridge-events";
import { connected } from "@/lib/desktop/bridge/bridge-open-path";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { countText } from "@/lib/i18n/format";
import { api } from "@/lib/net/api";
import { listSessionProjects } from "@/lib/projects/list-projects";
import { useSessionStore } from "@/lib/session-store";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { openNewChat } from "@/lib/tabs/navigation/open-session";
import { setLinkNotice, type LinkNotice } from "./link-notice";
import { MAX_LINK_MESSAGE, linkedModel, linkedProject, parseNewChatLink, withoutActions, type LinkProject } from "./new-chat-link";

function callable(name: string): boolean {
  const { functions } = useFunctions.getState();
  // Until the list is read, any name counts as one.
  return functions.length === 0 || functions.some((fn) => fn.name === name);
}

/** Whether the prepared chat is still open with its message unsent. */
function waiting(chat: string): boolean {
  return useCenterTabs.getState().tabs.some((tab) => tab.sessionId === chat)
    && !useSessionStore.getState().messageOrder[chat]?.length;
}

export async function openChatLink(raw: string): Promise<void> {
  const link = parseNewChatLink(raw);
  if (!link) return;
  if (link.tooLong) {
    showToast(translateText(
      `The link's message is longer than ${countText(translateText, MAX_LINK_MESSAGE)} characters, so no conversation was prepared.`,
      `链接中的消息超过 ${countText(translateText, MAX_LINK_MESSAGE)} 个字符，因此没有准备对话。`), { tone: "error" });
    return;
  }
  const chat = openNewChat({ fresh: true });
  showCenterSurface();
  // The text is there at once; the project and the model follow when the Worker has answered.
  if (link.message) queueComposerPrompt(chat, { text: withoutActions(link.message, callable), autoSend: false });
  if (link.message || link.project || link.model) setLinkNotice(chat, {});
  if (!link.project && !link.model) return;
  await connected();
  const missing: LinkNotice = {};
  const unset: string[] = [];
  if (link.project) {
    try {
      const list = await listSessionProjects<{ session_id?: string | null; projects?: LinkProject[] }>(null);
      if (!waiting(chat)) return;
      const project = linkedProject(list?.projects ?? [], link.project);
      if (!project) missing.noProject = link.project;
      // A project the person chose meanwhile stays.
      else if (!useSessionStore.getState().pendingProjectsByChat[chat]) {
        useSessionStore.getState().setPendingProject(chat, project.id);
        window.dispatchEvent(new Event("project-changed"));
      }
    } catch {
      unset.push(link.project);
    }
  }
  if (link.model) {
    try {
      const model = linkedModel(await api.listEnabledModels(), link.model);
      if (!waiting(chat)) return;
      if (!model) missing.noModel = link.model;
      else if (!await updatePendingAgentModel(chat, { provider: model.provider, id: model.id })) {
        await pickBranchModel(chat, model.provider, model.id);
      }
    } catch {
      unset.push(link.model);
    }
  }
  if (unset.length) missing.unset = unset;
  if (Object.keys(missing).length && waiting(chat)) setLinkNotice(chat, missing);
}
